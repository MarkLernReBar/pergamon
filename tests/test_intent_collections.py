"""Collections question routing, bound to the real registry."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.collections import interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry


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


def _route(question: str) -> Route:
    route = interpret(question)
    assert route is not None, question
    return route


def _validate(registry: ProviderRegistry, route: Route) -> None:
    for item in (*route.calls, *route.alternatives):
        registry.validate(item)


def _calls(route: Route) -> list[tuple[str, str]]:
    return [(item.provider, item.capability) for item in route.calls]


@pytest.mark.parametrize(
    ("question", "expected", "kind"),
    (
        ("Find the paper with DOI 10.1038/nature12373.", ("crossref", "works.get"), "papers"),
        ("What is the title of PMID 23903748?", ("pubmed", "articles.get"), "papers"),
        (
            "Find the book 'The Left Hand of Darkness' by Ursula K. Le Guin.",
            ("openlibrary", "books.search"),
            "lookup",
        ),
        ("Find the Open Library work OL35623W.", ("openlibrary", "works.get"), "lookup"),
        (
            "Find Monet's Water Lilies at the Art Institute of Chicago.",
            ("artic", "artworks.search"),
            "lookup",
        ),
        (
            "Find paintings by Monet at the Cleveland Museum of Art.",
            ("clevelandart", "artworks.search"),
            "lookup",
        ),
        ("Find the Art Institute of Chicago object 16568.", ("artic", "artworks.get"), "lookup"),
        (
            "Find the Cleveland Museum of Art accession 1958.39.",
            ("clevelandart", "artworks.get"),
            "lookup",
        ),
        (
            "Search the Internet Archive for jazz recordings.",
            ("internetarchive", "items.search"),
            "lookup",
        ),
        ("Get Internet Archive item LSC112018.", ("internetarchive", "items.get"), "lookup"),
        ("Find the Library of Congress item 2023871300.", ("loc", "items.get"), "lookup"),
        ("Find the dataset titled 'Global Climate Data'.", ("datacite", "dois.search"), "dataset"),
    ),
)
def test_executable_paraphrases_hit_the_right_source(
    registry: ProviderRegistry, question: str, expected: tuple[str, str], kind: str
) -> None:
    route = _route(question)
    assert route.calls and expected in _calls(route)
    assert route.kind == kind
    _validate(registry, route)


def test_doi_uses_exact_value_and_corroborating_indexes(registry: ProviderRegistry) -> None:
    route = _route("Look up DOI 10.1038/nature12373 and its publication date")
    assert _calls(route) == [
        ("crossref", "works.get"),
        ("openalex", "works.get"),
    ]
    assert route.calls[0].options == {"doi": "10.1038/nature12373"}
    assert route.calls[1].options == {"id": "10.1038/nature12373"}
    assert [(c.provider, c.capability) for c in route.alternatives] == [("datacite", "dois.get")]
    assert route.kind == "papers"
    _validate(registry, route)


def test_identifier_values_are_normalized(registry: ProviderRegistry) -> None:
    doi = _route("The article at https://doi.org/10.1038/NATURE12373 has what title?")
    assert doi.calls[0].options["doi"] == "10.1038/nature12373"
    work = _route("Read openlibrary work ol35623w")
    assert work.calls[0].options == {"work_id": "OL35623W"}
    archive = _route("Look up archive.org/details/LSC112018")
    assert archive.calls[0].options == {"identifier": "LSC112018"}
    _validate(registry, doi)
    _validate(registry, work)
    _validate(registry, archive)


def test_book_title_searches_keep_title_author_and_count(registry: ProviderRegistry) -> None:
    route = _route("Find 3 books titled 'Beloved' by Toni Morrison")
    call = route.calls[0]
    assert (call.provider, call.capability) == ("openlibrary", "books.search")
    assert call.options["query"] == "Beloved Toni Morrison"
    assert call.options["limit"] == 3
    assert route.subject == "Beloved"
    assert route.unique is True
    assert route.limit == 3
    assert {c.provider for c in route.alternatives} == {"loc", "internetarchive"}
    _validate(registry, route)


def test_scholarly_title_search_preserves_year(registry: ProviderRegistry) -> None:
    route = _route("Find the paper 'Attention Is All You Need' published in 2017")
    assert _calls(route) == [
        ("crossref", "works.search"),
        ("openalex", "works.search"),
    ]
    crossref, openalex = route.calls
    assert crossref.options["query"] == "Attention Is All You Need"
    assert crossref.options["filter"] == "from-pub-date:2017-01-01,until-pub-date:2017-12-31"
    assert openalex.options["filter"] == (
        "from_publication_date:2017-01-01,to_publication_date:2017-12-31"
    )
    assert route.subject == "Attention Is All You Need"
    assert route.unique is True
    _validate(registry, route)


def test_art_search_respects_institution_and_artist(registry: ProviderRegistry) -> None:
    route = _route("Which Monet paintings does the Cleveland Museum of Art hold?")
    assert _calls(route) == [("clevelandart", "artworks.search")]
    assert "Monet" in route.calls[0].options["query"]
    both = _route("Search museum collections for Monet")
    assert set(_calls(both)) == {("artic", "artworks.search"), ("clevelandart", "artworks.search")}
    assert both.subject == "Monet"
    _validate(registry, route)
    _validate(registry, both)


def test_art_object_lookup_by_number(registry: ProviderRegistry) -> None:
    chicago = _route("Art Institute of Chicago object 16568")
    assert chicago.calls[0].options == {"artwork_id": 16568}
    cleveland = _route("Cleveland Museum of Art accession 1958.39")
    assert cleveland.calls[0].options == {"artwork_id": "1958.39"}
    bare = _route("Find 1958.39 at the Cleveland Museum of Art")
    assert bare.calls[0].options == {"artwork_id": "1958.39"}
    _validate(registry, chicago)
    _validate(registry, cleveland)
    _validate(registry, bare)


def test_cross_identifier_and_book_isbn(registry: ProviderRegistry) -> None:
    pmid = _route("What is the PMID of DOI 10.1038/nature12373?")
    assert (pmid.calls[0].provider, pmid.calls[0].capability) == (
        "pubmed",
        "articles.search",
    )
    assert pmid.calls[0].options["query"] == '"10.1038/nature12373"[doi]'
    isbn = _route("Find the book with ISBN 978-0-441-17271-9")
    assert isbn.calls[0].options == {"query": "isbn:9780441172719"}
    _validate(registry, pmid)
    _validate(registry, isbn)


@pytest.mark.parametrize(
    "question",
    (
        "Find a book",
        "Find a paper",
        "Find an artwork",
        "Find an Internet Archive item",
        "Find a dataset",
        "Find accession 1958.39",
        "Find the paper by its DOI",
    ),
)
def test_missing_input_asks_for_the_specific_value(question: str) -> None:
    route = _route(question)
    assert route.clarify and not route.calls and not route.unsupported


@pytest.mark.parametrize(
    "question",
    (
        "Find the painting at the Metropolitan Museum of Art",
        "Find the Mona Lisa at the Louvre",
        "Summarize the paper with DOI 10.1038/nature12373",
        "Download the PDF for DOI 10.1038/nature12373",
        "Find the price of the painting at the Art Institute of Chicago",
        "Find the opening hours of the Cleveland Museum of Art",
    ),
)
def test_unavailable_or_non_metadata_requests_abstain(question: str) -> None:
    route = _route(question)
    assert route.unsupported and not route.calls and not route.clarify


@pytest.mark.parametrize(
    "question",
    (
        "Book a flight to Chicago",
        "Find paper towels",
        "Find an article of clothing",
        "Find the book value of my car",
        "Find book reviews of Dune",
        "Find a dinosaur at the museum",
        "How does aspirin work?",
        "What are the symptoms of diabetes?",
        "Find book reviews in the newspaper archive",
        "Find the publication date of a novel approach",
        "Find a painting contractor in Chicago",
        "Find the paper in the New York Times",
        "Find the archive item in my email",
        "Find a print shop",
        "Find a drawing tablet",
    ),
)
def test_incidental_words_do_not_become_calls(question: str) -> None:
    assert interpret(question) is None, question


def test_generated_calls_are_registry_valid(registry: ProviderRegistry) -> None:
    questions = (
        "Find the paper with PMID 23903748",
        "Find the book Dune in the Library of Congress catalog",
        "Find the dataset with DOI 10.5281/zenodo.25107763",
        "Find the digitized item LSC112018",
        "Find the archived recording 'Kind of Blue'",
        "Find Monet at the museum in Chicago",
        "Find Van Gogh's Sunflowers at the museum",
        "Find papers about graph neural networks published between 2018 and 2020",
    )
    for question in questions:
        route = _route(question)
        assert route.calls or route.clarify or route.unsupported
        _validate(registry, route)
