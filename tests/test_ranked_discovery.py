"""Task-oriented discovery tests over the real registry.

Discovery is advertised to agents as "describe the task, get ranked sources", so
the thing worth testing is whether realistic requests land on the providers and
capabilities that can actually answer them.  The tables below are the measured
evaluation set: one row per task, spanning every domain the registry covers,
paired with the sources that genuinely answer it.

Two kinds of assertions live here:

* quality - each task must surface an expected source near the top, and the
  aggregate hit rate must stay high (the thresholds were measured against the
  previous literal-substring implementation, which is reconstructed below and
  compared directly so the improvement is a test, not a claim);
* behaviour - the contracts the registry already had: empty queries list
  everything in a stable order, exact identifiers win, ranking is deterministic,
  and a request whose subject the registry knows nothing about returns nothing
  instead of matching on a common word.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterable, Iterator

import httpx
import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.providers.base import SourceAdapter
from pergamon.providers.crossref import CrossrefAdapter
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

# (task, providers that can answer it)
PROVIDER_TASKS: tuple[tuple[str, tuple[str, ...]], ...] = (
    # scholarly communication and research data
    (
        "find recent academic papers about protein structure prediction",
        ("alphafold", "arxiv", "crossref", "europepmc", "pubmed"),
    ),
    ("search biomedical literature about CRISPR", ("europepmc", "pubmed")),
    ("doi metadata for a paper", ("crossref", "datacite")),
    ("find a paper by its digital object identifier", ("crossref", "datacite")),
    ("search research datasets on harvard dataverse", ("harvarddataverse",)),
    ("harvest records from an oai pmh repository", ("oai",)),
    ("researcher profile on orcid", ("orcid",)),
    # biomedical and life sciences
    ("look up a clinical trial for melanoma", ("clinicaltrials",)),
    ("get the abstract of a pubmed article", ("pubmed",)),
    ("protein entry lookup in uniprot", ("uniprot",)),
    ("compound properties for aspirin", ("pubchem", "chembl")),
    ("drug label information for ibuprofen", ("openfda",)),
    ("food recalls for listeria", ("openfda",)),
    ("nutrition facts from a barcode", ("openfoodfacts",)),
    ("find vegetarian products with a nutriscore", ("openfoodfacts",)),
    ("species taxonomy for the red fox", ("gbif", "inaturalist")),
    ("wildlife observations of bald eagles", ("inaturalist", "gbif")),
    # security
    ("has this CVE ever been exploited in the wild", ("cisa", "firstepss")),
    ("epss probability score for a vulnerability", ("firstepss",)),
    ("is this npm package affected by a known vulnerability", ("osv",)),
    ("when does ubuntu reach end of life", ("endoflife",)),
    # software registries and developer data
    ("find python packages for parsing PDFs", ("pypi",)),
    ("npm package metadata for react", ("npmjs",)),
    ("latest version of a rust crate", ("crates",)),
    ("search maven artifacts for spring boot", ("maven",)),
    ("check the tags of a docker image", ("dockerhub",)),
    ("php package on packagist", ("packagist",)),
    ("github repository stars for a project", ("github",)),
    ("stack overflow answers about asyncio", ("stackexchange",)),
    ("hacker news discussion about rust", ("hackernews",)),
    ("dev to article about typescript", ("devto",)),
    # jobs
    ("open job postings on a companys ashby board", ("ashby",)),
    ("list all greenhouse jobs for a company", ("greenhouse",)),
    ("jobs at a company using workday", ("workday",)),
    ("salary ranges in open postings", ("ashby",)),
    (
        "remote software engineering vacancies",
        (
            "lever",
            "greenhouse",
            "ashby",
            "workable",
            "breezy",
            "smartrecruiters",
            "pinpoint",
            "bamboohr",
            "workday",
        ),
    ),
    # government, law and public money
    ("search US federal regulations about water quality", ("regulations", "federalregister")),
    ("recent federal register documents about vehicle emissions", ("federalregister",)),
    ("find state legislation about housing", ("openstates",)),
    ("US court opinions about copyright", ("courtlistener",)),
    ("how much federal contract money did a company receive", ("usaspending",)),
    ("grant money awarded by a federal agency", ("usaspending",)),
    ("SEC filings for apple by ticker", ("sec",)),
    ("legal entity identifier lookup for a company", ("gleif",)),
    ("find a doctors NPI number in texas", ("npi",)),
    # earth, weather and space
    ("what is the weather forecast for Berlin tomorrow", ("openmeteo", "nws")),
    ("weather alerts for a US county", ("nws",)),
    ("how high is this coordinate above sea level", ("opentopodata",)),
    ("recent earthquakes near Japan", ("usgs",)),
    ("how strong was the last earthquake in chile", ("usgs",)),
    ("when is the next rocket launch", ("launchlibrary",)),
    ("where is the international space station right now", ("wheretheiss",)),
    ("get the current position of a satellite", ("wheretheiss",)),
    ("spaceflight news about Starship", ("spaceflightnews",)),
    ("NASA images of the moon landing", ("nasaimages",)),
    # open data
    ("search an open data portal for housing datasets", ("socrata", "ckan", "open-data-finder")),
    ("query a socrata dataset with soql", ("socrata",)),
    ("query an arcgis feature layer", ("arcgis",)),
    ("world bank gdp indicator for kenya", ("worldbank",)),
    # reference, media and culture
    ("public holidays in Germany 2025", ("nagerdate",)),
    ("which holidays fall on a weekday next year in France", ("nagerdate",)),
    ("national parks in Utah", ("nps",)),
    ("breweries in Denver", ("openbrewerydb",)),
    ("definition and synonyms of a word", ("dictionaryapi", "datamuse")),
    ("words that rhyme with orange", ("datamuse",)),
    ("pokemon type chart for fire", ("pokeapi",)),
    ("nobel prize winners in physics 2021", ("nobelprize",)),
    ("public domain books by mark twain", ("gutendex",)),
    ("wikipedia article about the eiffel tower", ("wikipedia",)),
    ("wikidata entity for berlin", ("wikidata",)),
    ("openly licensed images of cats", ("openverse",)),
    ("read an rss feed from a blog", ("feeds",)),
    ("list wordpress posts on a site", ("wordpress",)),
)

# (task, (provider, capability) pairs that can answer it)
CAPABILITY_TASKS: tuple[tuple[str, tuple[tuple[str, str], ...]], ...] = (
    ("get a crossref work by DOI", (("crossref", "works.get"),)),
    ("search arxiv papers", (("arxiv", "papers.search"),)),
    ("get one arxiv paper by id", (("arxiv", "papers.get"),)),
    ("search clinicaltrials studies", (("clinicaltrials", "studies.search"),)),
    ("get a clinical trial record by NCT id", (("clinicaltrials", "studies.get"),)),
    ("get pubmed article summary by pmid", (("pubmed", "articles.get"),)),
    ("search europe pmc full text", (("europepmc", "articles.search"),)),
    ("get a datacite doi record", (("datacite", "dois.get"),)),
    ("query a socrata dataset with SoQL", (("socrata", "records.query"),)),
    ("search an arcgis feature layer", (("arcgis", "layers.query"),)),
    ("search ckan packages in a portal", (("ckan", "packages.search"),)),
    ("query data store resource rows", (("ckan", "datastore.search"),)),
    ("list greenhouse jobs for a board", (("greenhouse", "jobs.list"),)),
    ("get a lever posting by id", (("lever", "postings.get"),)),
    ("get a workable job by shortcode", (("workable", "jobs.get"),)),
    ("search a workday career site", (("workday", "jobs.search"),)),
    ("search npm packages", (("npmjs", "packages.search"),)),
    ("get an npm package by name", (("npmjs", "packages.get"),)),
    ("query osv vulnerabilities by package version", (("osv", "vulnerabilities.query"),)),
    ("get an osv vulnerability by id", (("osv", "vulnerabilities.get"),)),
    ("list active weather alerts", (("nws", "alerts.active"),)),
    ("get a weather forecast for coordinates", (("openmeteo", "forecast.get"),)),
    ("geocode a city name", (("openmeteo", "geocoding.search"),)),
    ("search earthquakes by magnitude", (("usgs", "earthquakes.search"),)),
    ("get the current position of a satellite", (("wheretheiss", "satellites.get"),)),
    ("list upcoming launches", (("launchlibrary", "launches.upcoming"),)),
    ("search nasa media assets", (("nasaimages", "media.search"),)),
    ("get a world bank indicator series for a country", (("worldbank", "indicators.series"),)),
    ("list countries and regions from the world bank", (("worldbank", "countries.list"),)),
    ("search lei records", (("gleif", "lei-records.search"),)),
    ("get an npi provider by npi number", (("npi", "providers.get"),)),
    ("search federal register documents", (("federalregister", "documents.search"),)),
    ("list federal register agencies", (("federalregister", "agencies.list"),)),
    ("search regulatory documents", (("regulations", "documents.search"),)),
    ("search federal awards by keyword", (("usaspending", "awards.search"),)),
    ("get sec company submissions by ticker", (("sec", "companies.get"),)),
    ("search wikidata entities", (("wikidata", "entities.search"),)),
    ("get a wikipedia page by title", (("wikipedia", "pages.get"),)),
    ("get dictionary entries for a word", (("dictionaryapi", "entries.get"),)),
    ("find rhyming words", (("datamuse", "words.rhymes"),)),
    ("get a pokemon by name", (("pokeapi", "pokemon.get"),)),
    ("search gutenberg books", (("gutendex", "books.search"),)),
    ("search open food facts products", (("openfoodfacts", "products.search"),)),
    ("get a product by barcode", (("openfoodfacts", "products.get"),)),
    ("search fda drug labels", (("openfda", "drug.labels.search"),)),
    ("search food and drug recalls", (("openfda", "recalls.search"),)),
    ("list public holidays for a country", (("nagerdate", "holidays.list"),)),
    ("get a github repository", (("github", "repos.get"),)),
    ("get one uniprot entry by accession", (("uniprot", "proteins.get"),)),
    ("search hacker news stories and comments", (("hackernews", "search"),)),
    ("list park alerts", (("nps", "alerts.list"),)),
)


def _gateway() -> HttpGateway:
    """An HTTP gateway that cannot reach the network, for registry-only tests."""
    return HttpGateway(
        Settings(env="development"),
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )


def _build(gateway: HttpGateway) -> ProviderRegistry:
    return ProviderRegistry(build_adapters(Settings(env="development"), gateway))


@pytest.fixture(scope="module")
def registry() -> Iterator[ProviderRegistry]:
    gateway = _gateway()
    try:
        yield _build(gateway)
    finally:
        asyncio.run(gateway.close())


@pytest.fixture
def fresh_registry() -> Iterator[ProviderRegistry]:
    gateway = _gateway()
    try:
        yield _build(gateway)
    finally:
        asyncio.run(gateway.close())


def _ids(items: Iterable[object], attribute: str) -> list[str]:
    return [getattr(item, attribute) for item in items]


def _literal_baseline_search(registry: ProviderRegistry, query: str, limit: int = 5) -> list[str]:
    """The pre-ranking implementation, kept here as the measuring stick.

    It matched the whole query string as a substring of id, name, description or
    capability id, which is why natural-language requests returned nothing.
    """
    needle = query.casefold().strip()
    scored: list[tuple[int, str, str]] = []
    for summary in registry.summaries():
        haystacks = [
            summary.id.casefold(),
            summary.name.casefold(),
            summary.description.casefold(),
        ]
        capability_ids = [capability.casefold() for capability in summary.capabilities]
        if haystacks[0].startswith(needle) or haystacks[1].startswith(needle):
            score = 0
        elif any(needle in value for value in haystacks):
            score = 1
        elif any(needle in capability for capability in capability_ids):
            score = 2
        else:
            continue
        scored.append((score, summary.name.casefold(), summary.id))
    scored.sort()
    return [provider_id for _, _, provider_id in scored[:limit]]


def _hit_rate(rows: list[tuple[list[str], set[str]]], k: int) -> float:
    hits = sum(1 for ids, expected in rows if expected & set(ids[:k]))
    return hits / len(rows)


# ---------------------------------------------------------------------------
# Ranking quality on realistic tasks
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(("task", "expected"), PROVIDER_TASKS)
def test_task_finds_a_relevant_provider(registry: ProviderRegistry, task, expected) -> None:
    found = _ids(registry.search(task, limit=3), "id")
    assert set(found) & set(expected), f"{task!r} -> {found}"


def test_state_bill_suggestions_require_a_matching_jurisdiction(registry):
    other = "Find bills in the Oregon legislature about water rights"
    choices = registry.rank_capabilities(other, limit=5)
    assert choices[0] == ("openstates", "bills.search")
    assert not any(provider == "wa-bills" for provider, _ in choices)
    assert "wa-bills" not in {item.id for item in registry.search(other, limit=5)}
    assert registry.rank_capabilities("WA legislative bill history", limit=1) == [
        ("wa-bills", "bills.history")
    ]


@pytest.mark.parametrize(
    ("query", "declined"),
    [
        ("Please book me a hotel room in Oslo", True),
        ("Reserve a table for four tonight", True),
        ("Book about hotel history", False),
        ("Which hotel management companies run 10 hotels in Ohio?", False),
    ],
)
def test_requests_to_book_are_declined(registry, query, declined):
    assert (registry.rank_capabilities(query, limit=3) == []) is declined


def test_rank_the_resource_requested_after_a_description_of_the_project(registry):
    query = (
        "I'm writing a blog post about Iceland and need a photograph of a glacier "
        "with a Creative Commons license and artist attribution."
    )
    assert registry.rank_capabilities(query, limit=1) == [("openverse", "images.search")]


def test_provider_ranking_beats_the_literal_baseline(registry: ProviderRegistry) -> None:
    new_rows: list[tuple[list[str], set[str]]] = []
    baseline_rows: list[tuple[list[str], set[str]]] = []
    for task, expected in PROVIDER_TASKS:
        new_rows.append((_ids(registry.search(task, limit=3), "id"), set(expected)))
        baseline_rows.append((_literal_baseline_search(registry, task, limit=3), set(expected)))

    new_hit1 = _hit_rate(new_rows, 1)
    baseline_hit3 = _hit_rate(baseline_rows, 3)
    assert new_hit1 >= 0.9, f"top-1 hit rate {new_hit1:.2f} is too low"
    assert baseline_hit3 < 0.2, f"baseline unexpectedly found sources: {baseline_hit3:.2f}"
    assert new_hit1 > baseline_hit3


def test_provider_ranking_keeps_expected_sources_inside_the_top_three(
    registry: ProviderRegistry,
) -> None:
    rows = [
        (_ids(registry.search(task, limit=3), "id"), set(expected))
        for task, expected in PROVIDER_TASKS
    ]
    assert _hit_rate(rows, 3) == 1.0


@pytest.mark.parametrize(("task", "expected"), CAPABILITY_TASKS)
def test_task_finds_a_relevant_capability(registry: ProviderRegistry, task, expected) -> None:
    found = [
        (match.provider, match.capability) for match in registry.search_capabilities(task, limit=3)
    ]
    assert set(found) & set(expected), f"{task!r} -> {found}"


def test_capability_ranking_keeps_expected_capabilities_inside_the_top_three(
    registry: ProviderRegistry,
) -> None:
    rows = [
        (
            [
                f"{match.provider}:{match.capability}"
                for match in registry.search_capabilities(task, limit=3)
            ],
            {f"{provider}:{capability}" for provider, capability in expected},
        )
        for task, expected in CAPABILITY_TASKS
    ]
    assert _hit_rate(rows, 3) == 1.0
    assert _hit_rate(rows, 1) >= 0.85


def test_verb_choice_decides_between_search_and_get(registry: ProviderRegistry) -> None:
    search_hit = registry.search_capabilities("search npm packages", limit=1)
    get_hit = registry.search_capabilities("get an npm package by name", limit=1)
    assert (search_hit[0].provider, search_hit[0].capability) == ("npmjs", "packages.search")
    assert (get_hit[0].provider, get_hit[0].capability) == ("npmjs", "packages.get")


# ---------------------------------------------------------------------------
# Natural language handling
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("singular", "plural"),
    [
        ("paper", "papers"),
        ("vulnerability", "vulnerabilities"),
        ("holiday", "holidays"),
        ("earthquake", "earthquakes"),
        ("job posting", "job postings"),
        ("patent", "patents"),
    ],
)
def test_inflection_does_not_change_the_top_hit(
    registry: ProviderRegistry, singular: str, plural: str
) -> None:
    assert _ids(registry.search(singular, limit=1), "id") == _ids(
        registry.search(plural, limit=1), "id"
    )


@pytest.mark.parametrize(
    ("task", "expected"),
    [
        ("how much does this role pay", "ashby"),
        ("find salary data for a posting", "ashby"),
        ("find a physician by name", "npi"),
        ("rocket launch schedule", "launchlibrary"),
        ("words that rhyme with orange", "datamuse"),
        ("meaning of a word", "dictionaryapi"),
        ("seismic activity", "usgs"),
        ("computer vulnerability advisory", "osv"),
        ("public holiday calendar", "nagerdate"),
        ("national park campground", "nps"),
    ],
)
def test_common_intent_aliases_reach_the_right_source(
    registry: ProviderRegistry, task: str, expected: str
) -> None:
    assert expected in _ids(registry.search(task, limit=3), "id"), task


def test_common_words_do_not_attract_unrelated_sources(registry: ProviderRegistry) -> None:
    # No subject the registry can serve: verbs and prepositions must not count as
    # a match on their own.
    assert "epo-patents" in _ids(registry.search("search patents about batteries", limit=3), "id")
    assert registry.search("book a hotel in tokyo") == []
    assert registry.search("find flights to paris") == []
    assert registry.search("send an email to a customer") == []
    assert registry.search_capabilities("book a hotel in tokyo") == []


def test_verb_only_query_falls_back_to_the_literal_listing(registry: ProviderRegistry) -> None:
    """A request with no subject keeps the historical "what mentions this" list."""
    providers = registry.search("get", limit=5)
    assert 0 < len(providers) <= 5
    capabilities = registry.search_capabilities("get", limit=5)
    assert 0 < len(capabilities) <= 5
    assert all("get" in capability.capability for capability in capabilities)


def test_topical_query_is_not_diluted_by_noise(registry: ProviderRegistry) -> None:
    ids = _ids(registry.search("list open job postings on company career sites", limit=5), "id")
    job_boards = {
        "ashby",
        "bamboohr",
        "breezy",
        "greenhouse",
        "lever",
        "pinpoint",
        "smartrecruiters",
        "workable",
        "workday",
    }
    assert set(ids) & job_boards
    assert not set(ids) & {"usgs", "pokeapi", "nobelprize", "openbrewerydb", "nagerdate"}


def test_punctuation_and_whitespace_are_ignored(registry: ProviderRegistry) -> None:
    plain = _ids(registry.search("earthquake catalog", limit=1), "id")
    assert plain == _ids(registry.search("  EARTHQUAKE, catalog!! ", limit=1), "id")
    assert plain == _ids(registry.search("earthquake-catalog", limit=1), "id")


# ---------------------------------------------------------------------------
# Preserved contracts
# ---------------------------------------------------------------------------


def test_empty_query_lists_every_provider_in_name_order(registry: ProviderRegistry) -> None:
    everything = registry.search("", limit=3000)
    assert len(everything) == 1875
    assert {summary.id for summary in everything} == {
        adapter.provider_id for adapter in registry.all()
    }
    names = [summary.name.casefold() for summary in everything]
    assert names == sorted(names)
    assert _ids(registry.search("   ", limit=5), "id") == _ids(everything[:5], "id")


def test_empty_capability_query_lists_capabilities_in_registry_order(
    registry: ProviderRegistry,
) -> None:
    listed = registry.search_capabilities("", limit=5000)
    expected = [
        (adapter.provider_id, capability.id)
        for adapter in registry.all()
        for capability in adapter.descriptor.capabilities
    ]
    assert [(match.provider, match.capability) for match in listed] == expected
    assert len(listed) == 3945
    assert [
        (match.provider, match.capability) for match in registry.search_capabilities("", limit=3)
    ] == expected[:3]


@pytest.mark.parametrize(
    "provider_id",
    [adapter.provider_id for adapter in build_adapters(Settings(env="development"), _gateway())],
)
def test_provider_identifier_short_circuits_to_that_provider(
    registry: ProviderRegistry, provider_id: str
) -> None:
    assert _ids(registry.search(provider_id, limit=3), "id")[0] == provider_id


def test_display_names_and_spaced_identifiers_resolve(registry: ProviderRegistry) -> None:
    assert _ids(registry.search("National Weather Service", limit=3), "id")[0] == "nws"
    assert _ids(registry.search("hacker news", limit=3), "id")[0] == "hackernews"
    assert _ids(registry.search("Endoflife.date", limit=3), "id")[0] == "endoflife"


def test_capability_identifiers_resolve_exactly(registry: ProviderRegistry) -> None:
    for query in ("works.search", "crossref.works.search", "crossref works search"):
        match = registry.search_capabilities(query, limit=1)[0]
        assert (match.provider, match.capability) == ("crossref", "works.search")
    match = registry.search_capabilities("repositories.search", limit=1)[0]
    assert (match.provider, match.capability) == ("dockerhub", "repositories.search")
    # The same namespaced capability id identifies its provider.
    assert _ids(registry.search("repositories.search", limit=1), "id") == ["dockerhub"]


def test_limit_is_respected(registry: ProviderRegistry) -> None:
    assert len(registry.search("papers", limit=1)) == 1
    assert len(registry.search("papers", limit=0)) == 0
    assert len(registry.search_capabilities("search", limit=2)) == 2
    assert len(registry.search_capabilities("search", limit=0)) == 0


def test_ranking_is_deterministic(
    registry: ProviderRegistry, fresh_registry: ProviderRegistry
) -> None:
    task = "find recent academic papers about protein structure prediction"
    first = _ids(registry.search(task, limit=10), "id")
    second = _ids(registry.search(task, limit=10), "id")
    other_instance = _ids(fresh_registry.search(task, limit=10), "id")
    assert first == second == other_instance

    capabilities = [
        (m.provider, m.capability) for m in registry.search_capabilities(task, limit=10)
    ]
    again = [(m.provider, m.capability) for m in registry.search_capabilities(task, limit=10)]
    assert capabilities == again


def test_token_index_is_built_once_and_reused(fresh_registry: ProviderRegistry) -> None:
    assert fresh_registry._provider_index_cache is None
    fresh_registry.search("earthquakes")
    provider_index = fresh_registry._provider_index_cache
    assert provider_index is not None
    fresh_registry.search("clinical trials")
    fresh_registry.search("npm packages")
    assert fresh_registry._provider_index_cache is provider_index

    assert fresh_registry._capability_index_cache is None
    fresh_registry.search_capabilities("earthquakes")
    capability_index = fresh_registry._capability_index_cache
    assert capability_index is not None
    assert capability_index is not provider_index
    fresh_registry.search_capabilities("weather alerts")
    assert fresh_registry._capability_index_cache is capability_index


def test_unknown_query_returns_nothing(registry: ProviderRegistry) -> None:
    assert registry.search("zzzzqqqq wombat") == []
    assert registry.search_capabilities("zzzzqqqq wombat") == []


def test_single_provider_registry_still_answers() -> None:
    """A one-source registry (as used by adapters and tests) must not go silent."""
    http = _gateway()
    try:
        adapter: SourceAdapter = CrossrefAdapter(http)
        small = ProviderRegistry([adapter])
        assert _ids(small.search("crossref", limit=3), "id") == ["crossref"]
        assert _ids(small.search("scholarly works about proteins", limit=3), "id") == ["crossref"]
        assert small.search_capabilities("works.search", limit=1)[0].provider == "crossref"
    finally:
        asyncio.run(http.close())


def test_repeated_queries_stay_fast(registry: ProviderRegistry) -> None:
    task = "find recent academic papers about protein structure prediction"
    registry.search(task)  # build the index first
    started = time.perf_counter()
    for _ in range(50):
        registry.search(task)
        registry.search_capabilities(task)
    elapsed = time.perf_counter() - started
    assert elapsed < 2.0, f"100 ranked queries took {elapsed:.2f}s"
