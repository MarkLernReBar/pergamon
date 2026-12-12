from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.questions import Report


def _question(settings, question, publisher, budget=4):
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(publisher), resolve_dns=False)
    ) as client:
        result = client.post("/v1/ask", json={"question": question, "max_calls": budget})
        return Report.model_validate(result.raise_for_status().json())


def test_distinct_definitions_are_citable_even_when_the_word_repeats(settings):
    def entry(meaning):
        return {
            "word": "spring",
            "meanings": [{"partOfSpeech": "noun", "definitions": [{"definition": meaning}]}],
        }

    responses = [entry("A season of the year."), entry("A natural source of water.")]

    def respond(req):
        assert req.url.path.endswith("/entries/en/spring")
        return httpx.Response(200, json=responses)

    def answers():
        result = _question(settings, "What does the English word spring mean?", respond)
        assert result.status == "complete" and len(result.rows) == 2
        return {
            r.key: r.fields["meanings"].value[0]["definitions"][0]["definition"]
            for r in result.rows
        }

    first = answers()
    responses.reverse()
    assert first == answers()
    assert set(first.values()) == {"A season of the year.", "A natural source of water."}


def test_only_a_published_history_section_can_answer_a_history_question(settings):
    article = "An entry with a very long introduction. " * 40

    def respond(req):
        assert req.url.params["titles"] == "pencil"
        assert "exintro" not in req.url.params
        return httpx.Response(
            200,
            json={
                "query": {
                    "pages": [
                        {
                            "pageid": 101,
                            "title": "Pencil",
                            "extract": article,
                            "fullurl": "https://en.wikipedia.org/wiki/Pencil",
                        }
                    ]
                }
            },
        )

    q = "What does Wikipedia say about the history of the pencil?"
    partial = _question(settings, q, respond)
    assert partial.status == "partial" and partial.rows[0].gaps.get("history_excerpt")
    quote = "Writing tools date back many centuries."
    article += "\n== History ==\n" + quote + "\n== Modern use ==\nOther material."
    result = _question(settings, q, respond)
    field = result.rows[0].fields["history_excerpt"]
    assert result.status == "complete" and field.value == quote
    assert field.path == "facts.history_excerpt"


def test_word_suggestions_respect_prefix_even_when_the_publisher_is_fuzzy(settings):
    r = _question(
        settings,
        "Which common words start with the letters plu?",
        lambda req: httpx.Response(
            200, json=[{"word": "blue"}, {"word": "plum"}, {"word": "plush"}]
        ),
    )
    assert [row.fields["title"].value for row in r.rows] == ["plum", "plush"]


def test_complex_creature_name_and_units_are_recorded(settings):
    def respond(req):
        assert req.url.path.endswith("/pokemon/mr-mime")
        return httpx.Response(
            200,
            json={
                "name": "mr-mime",
                "id": 122,
                "height": 13,
                "weight": 545,
                "types": [{"type": {"name": "psychic"}}],
                "stats": [{"base_stat": 40, "stat": {"name": "hp"}}],
            },
        )

    r = _question(settings, "What type is the Pokémon Mr. Mime?", respond)
    assert r.status == "complete"
    fields = r.rows[0].fields
    assert fields["types"].value == ["psychic"]
    assert fields["stats"].value == {"hp": 40}
    assert fields["height_dm"].value == 13 and fields["weight_hg"].value == 545


@pytest.mark.parametrize(
    "question",
    [
        "What are Michael Jordan's stats?",
        "What are Megan's abilities?",
    ],
)
def test_personal_names_do_not_leave_as_creature_identifiers(settings, question):
    r = _question(settings, question, pytest.fail)
    assert not r.sources and r.status in {"unsupported", "clarify"}


@pytest.mark.parametrize("primary", [True, False])
def test_books_with_weather_words_check_the_text_format_and_exact_title(settings, primary):
    def respond(request):
        title = "Night Wind"
        if request.url.host == "gutendex.com":
            assert request.url.params["search"] == title
            if not primary:
                return httpx.Response(404)
            return httpx.Response(
                200,
                json={
                    "count": 1,
                    "results": [
                        {
                            "id": 101,
                            "title": title,
                            "media_type": "Text",
                            "authors": [{"name": "Example"}],
                            "formats": {
                                "text/html": "https://www.gutenberg.org/ebooks/101.html.images"
                            },
                        }
                    ],
                },
            )
        assert request.url.host == "archive.org"
        assert "mediatype:texts" in request.url.params["q"]
        return httpx.Response(
            200,
            json={
                "response": {
                    "numFound": 3,
                    "docs": [
                        {
                            "title": title,
                            "identifier": "audio",
                            "collection": ["gutenberg"],
                            "mediatype": "audio",
                        },
                        {
                            "title": title,
                            "identifier": "text",
                            "collection": ["gutenberg"],
                            "mediatype": "texts",
                        },
                        {
                            "title": title + " II",
                            "identifier": "other",
                            "collection": ["gutenberg"],
                            "mediatype": "texts",
                        },
                    ],
                }
            },
        )

    r = _question(
        settings, "Is Night Wind available as a free ebook from Project Gutenberg?", respond
    )
    (row,) = r.rows
    if primary:
        assert r.status == "complete" and len(r.sources) == 1
        assert row.fields["url"].value.endswith("101.html.images")
    else:
        assert r.status == "partial" and r.sources[0].status == "error"
        assert row.fields["collection"].value == "gutenberg"
        assert row.fields["title"].source == 1 and row.key == "internetarchive:text"
