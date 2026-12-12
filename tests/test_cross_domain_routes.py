import pytest

from pergamon.intent import interpret


@pytest.mark.parametrize(
    "task,provider,op",
    [
        (
            "How much did properties in the postcode NG1 5FS sell for?",
            "uk-land-registry",
            "house_prices.search",
        ),
        (
            "Near latitude 38.1, longitude -91.2 for USGS monitoring sites within five miles.",
            "usgs-water",
            "sites.nearby",
        ),
        ("Lookup the coordinates of Palermo, Italy.", "openmeteo", "geocoding.search"),
        ("Find a Wikidata item for Grace Hopper.", "wikidata", "entities.search"),
        (
            "Which TV series follows a chef returning to her parents' countryside inn?",
            "wikipedia",
            "pages.search",
        ),
    ],
)
def test_requested_artifact_outranks_background_words(task, provider, op):
    route = interpret(task)
    assert route and route.calls
    first = route.calls[0]
    assert (first.provider, first.capability) == (provider, op)
    if provider == "usgs-water":
        assert first.options["radius_km"] == pytest.approx(8.04672)


@pytest.mark.parametrize(
    "question",
    [
        "Look up the permit holder for Alpine Dairy Company.",
        "Find the legal registration of Granite Mountain Inc.",
        "Check which charity supports the park.",
    ],
)
def test_a_framing_clause_without_any_geographic_request_is_not_a_place(question):
    plan = interpret(question)
    assert not plan or all(c.provider != "photon" for c in plan.calls)


def test_legacy_external_links_are_retained_but_not_promoted_to_citations():
    from pergamon.research import Record
    from pergamon.tables import record_row

    record = Record(
        id="example:1", title="Example", kind="document", url="http://example.org/work", facts={}
    )
    assert "url" not in record_row(0, record).fields
    assert record.url == "http://example.org/work"
    secure = record.model_copy(update={"url": "https://example.org/work"})
    assert record_row(0, secure).fields["url"].value == secure.url


def test_arxiv_keeps_original_version_id_and_uses_https_for_the_article():
    from pergamon.mappers_scholarly import _arxiv_publication

    identifier = "http://arxiv.org/abs/2301.00001v2"
    article = _arxiv_publication("arxiv", {"id": identifier, "title": "Example"})
    assert article.identifiers["arxiv"] == identifier
    assert article.url == "https://arxiv.org/abs/2301.00001v2"
