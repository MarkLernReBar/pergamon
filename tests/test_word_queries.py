"""Offline routing for dictionary, rhyme, prefix, encyclopedia and creature lookups.

Every proposed call is validated against the real registry, so a renamed
capability or an out-of-range limit fails here rather than at request time. No
test contacts the network. Requests that are not an explicit word lookup, or
whose target is a clause, a language switch or an unnamed referent, must stay
uninterpreted so another rule (or the privacy boundary) can decide.
"""

from __future__ import annotations

import asyncio

import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.intents import Route
from pergamon.intents.words import WordQuery, interpret
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

LOOKUPS = (
    (
        "What does the word 'ephemeral' mean?",
        "definition",
        "ephemeral",
        "dictionaryapi",
        "entries.get",
    ),
    (
        "Define \u201cd\u00e9j\u00e0 vu\u201d.",
        "definition",
        "d\u00e9j\u00e0 vu",
        "dictionaryapi",
        "entries.get",
    ),
    (
        "definition of the term serendipity",
        "definition",
        "serendipity",
        "dictionaryapi",
        "entries.get",
    ),
    (
        "what's the meaning of the word \u2018tacet\u2019",
        "definition",
        "tacet",
        "dictionaryapi",
        "entries.get",
    ),
    (
        "What does 'kick the bucket' mean?",
        "definition",
        "kick the bucket",
        "dictionaryapi",
        "entries.get",
    ),
    (
        "what rhymes with d\u00e9j\u00e0 vu?",
        "rhyme",
        "d\u00e9j\u00e0 vu",
        "datamuse",
        "words.rhymes",
    ),
    ("words that rhyme with orange", "rhyme", "orange", "datamuse", "words.rhymes"),
    ("give me rhymes for silver lining", "rhyme", "silver lining", "datamuse", "words.rhymes"),
    (
        "what rhymes with song",
        "rhyme",
        "song",
        "datamuse",
        "words.rhymes",
    ),
    (
        "define the word translate",
        "definition",
        "translate",
        "dictionaryapi",
        "entries.get",
    ),
    ("find words that start with the letter q", "prefix", "q", "datamuse", "words.suggestions"),
    ("words that start with \u00e9p", "prefix", "\u00e9p", "datamuse", "words.suggestions"),
    ("complete the word 'zh'", "prefix", "zh", "datamuse", "words.suggestions"),
    ("what words begin with the prefix pre", "prefix", "pre", "datamuse", "words.suggestions"),
    (
        "summarize the Wikipedia article on the Sengoku period",
        "summary",
        "the Sengoku period",
        "wikipedia",
        "pages.search",
    ),
    (
        "what does wikipedia say about otters?",
        "summary",
        "otters",
        "wikipedia",
        "pages.search",
    ),
    (
        "what is the wikipedia page titled 'Rhyme'?",
        "summary",
        "Rhyme",
        "wikipedia",
        "pages.get",
    ),
    (
        "list the titles of wikipedia articles about rhymed verse",
        "title",
        "rhymed verse",
        "wikipedia",
        "pages.search",
    ),
    ("which wikipedia pages are titled Rhyme", "title", "Rhyme", "wikipedia", "pages.search"),
    (
        "what type is the Pok\u00e9mon Mr. Mime?",
        "creature",
        "Mr. Mime",
        "pokeapi",
        "pokemon.get",
    ),
    ("pokedex entry for Bulbasaur", "creature", "Bulbasaur", "pokeapi", "pokemon.get"),
    ("tell me about the pok\u00e9mon Snorlax", "creature", "Snorlax", "pokeapi", "pokemon.get"),
    ("What are Pikachu's abilities?", "creature", "Pikachu", "pokeapi", "pokemon.get"),
    ("how tall is the pok\u00e9mon Onix", "creature", "Onix", "pokeapi", "pokemon.get"),
)

UNDECIDED = (
    "what is the capital of France?",
    "who won the 2018 World Cup?",
    "what is the weather in Oslo?",
    "what are the side effects of ibuprofen",
    "how many employees does Acme have?",
    "what is this?",
    "what does it mean?",
    "what does 'bank' mean in this contract?",
    "define the scope of the contract",
    "define the requirements",
    "what does the merger mean for staff",
    "what rhymes with love in Spanish",
    "translate the word casa",
    "write a poem that rhymes with blue",
    "write me a rhyme for blue",
    "write a song that rhymes with blue",
    "compose a limerick about Ottawa",
    "summarize the article on the Sengoku period",
    "what type is charizard",
    "how tall is Mount Everest",
    "what is the freezing point of water",
    "wikipedia",
    "",
)


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(env="development", request_timeout_seconds=2)
    http = HttpGateway(settings)
    provider_registry = ProviderRegistry(build_adapters(settings, http))
    yield provider_registry
    asyncio.run(http.close())


@pytest.mark.parametrize(("question", "lookup", "target", "provider", "capability"), LOOKUPS)
def test_lookup_is_typed_and_valid(
    registry: ProviderRegistry,
    question: str,
    lookup: str,
    target: str,
    provider: str,
    capability: str,
) -> None:
    route = interpret(question)
    assert isinstance(route, WordQuery), question
    assert isinstance(route, Route)
    assert route.lookup == lookup
    assert route.target == target
    assert route.subject == target
    assert route.kind == "lookup"
    assert len(route.calls) == 1
    assert route.clarify is None and route.unsupported is None
    item = route.calls[0]
    assert (item.provider, item.capability) == (provider, capability)
    registry.validate(item)


@pytest.mark.parametrize("question", UNDECIDED)
def test_unrelated_or_ambiguous_stays_uninterpreted(question: str) -> None:
    assert interpret(question) is None


def test_definition_keys_on_the_exact_written_form() -> None:
    route = interpret("what does the word \u2018tacet\u2019 mean?")
    assert isinstance(route, WordQuery)
    assert route.calls[0].options == {"word": "tacet"}
    assert route.unique is True


def test_rhyme_and_prefix_keep_the_target_and_a_bounded_limit() -> None:
    rhyme = interpret("what rhymes with d\u00e9j\u00e0 vu?")
    assert isinstance(rhyme, WordQuery)
    assert rhyme.calls[0].options == {"word": "d\u00e9j\u00e0 vu", "limit": 20}
    prefix = interpret("words that start with \u00c9p")
    assert isinstance(prefix, WordQuery)
    assert prefix.calls[0].options == {"prefix": "\u00c9p", "limit": 20}


def test_titled_page_reads_one_page_and_a_topic_searches() -> None:
    titled = interpret("what is the wikipedia page titled 'Rhyme'?")
    assert isinstance(titled, WordQuery)
    assert titled.calls[0].options == {"title": "Rhyme", "summary_only": True}
    topic = interpret("what does wikipedia say about otters?")
    assert isinstance(topic, WordQuery)
    assert topic.unique is False
    assert topic.calls[0].options == {"query": "otters", "limit": 3}


def test_creature_record_is_single_and_needs_evidence_in_the_question() -> None:
    route = interpret("pokedex entry for Bulbasaur")
    assert isinstance(route, WordQuery)
    assert route.unique is True
    assert route.calls[0].options == {"name": "Bulbasaur"}
    assert interpret("what type is diabetes") is None
    assert interpret("what type is Mount Everest") is None
