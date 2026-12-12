"""Interpret word-level lookups: definitions, rhymes, prefix completions.

A request only reaches these rules when it states the lookup the provider
performs. "What does 'tacet' mean" is a dictionary entry; "what does the board
mean by tacet" is not. The target keeps its own spelling, accents and internal
punctuation because the providers key their records on the exact string.
"""

from __future__ import annotations

import re
from typing import Literal

from pergamon.intents import Route, call

Lookup = Literal["definition", "rhyme", "prefix", "summary", "title", "creature"]


class WordQuery(Route):
    """A word or encyclopedia lookup whose target came from the question itself."""

    lookup: Lookup
    target: str


_QUESTION_TAIL = re.compile(r"[\s?.!,;:\u2026]+$")
_QUOTES = "\"'`\u2018\u2019\u201c\u201d\u00ab\u00bb"
_SPACES = re.compile(r"\s+")
_LETTER_CUE = re.compile(r"^(?:the\s+)?letters?\s+", re.I)
_CREATIVE_START = re.compile(
    r"^(?:please\s+|can you\s+|could you\s+)?"
    r"(?:translate|translation of|write|compose|draft|make up)\b",
    re.I,
)
_CREATIVE_WORK = re.compile(
    r"\b(?:write|compose|draft|make up|translate)\b.{0,40}"
    r"\b(?:poem|haiku|limerick|sonnet|song|lyrics|rhyme|rhymes|verse)\b",
    re.I,
)
_NON_TARGETS = frozenset(
    """
    it this that these those them they he she something anything nothing
    word words term terms phrase thing stuff name
    """.split()
)
# A definition names a lexical item, not a clause or a noun phrase with a scope.
_CLAUSE = re.compile(
    r"\b(?:of|for|to|in|with|about|from|and|or|that|which|is|are|was|were|should|must|"
    r"could|would|has|have)\b",
    re.I,
)
_ARTICLE_START = re.compile(r"^(?:the|a|an)\s+", re.I)
_DEFINITION = (
    re.compile(
        r"(?:please\s+|can you\s+|could you\s+)?(?:define|definition of)\s+the\s+"
        r"(?:word|term|phrase)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:please\s+|can you\s+|could you\s+)?(?:define|definition of)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"what\s+(?:does|do)\s+(?:the\s+)?(?:word\s+|term\s+|phrase\s+)?(?P<target>.+?)\s+mean",
        re.I | re.S,
    ),
    re.compile(
        r"what(?:'s| is)\s+the\s+(?:meaning|definition|sense)\s+of\s+"
        r"(?:the\s+)?(?:word\s+|term\s+|phrase\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:the\s+)?(?:meaning|definition)\s+of\s+(?:the\s+)?(?:word\s+|term\s+|phrase\s+)?"
        r"(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(r"(?P<target>.+?)\s+(?:definition|meaning)", re.I | re.S),
)

_RHYME = (
    re.compile(
        r"(?:please\s+)?(?:what|which)\s+(?:words?\s+)?(?:rhymes?\s+with|rhymes?\s+for)\s+"
        r"(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(r"(?:what|which)\s+words?\s+rhyme\s+with\s+(?P<target>.+)", re.I | re.S),
    re.compile(r"(?:the\s+)?words?\s+that\s+rhyme\s+with\s+(?P<target>.+)", re.I | re.S),
    re.compile(
        r"(?:find|give me|list|show me|get)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?"
        r"(?:rhymes?\s+(?:for|to|with)|words?\s+that\s+rhyme\s+with)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(r"(?:rhyming words|rhymes)\s+(?:for|to|of)\s+(?P<target>.+)", re.I | re.S),
)

_PREFIX = (
    re.compile(
        r"(?:please\s+)?(?:what|which)\s+words?\s+(?:start|begin|starting|beginning)\s+"
        r"with\s+(?:the\s+)?(?:letter\s+|prefix\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:find|list|show me|give me|get)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?words?\s+"
        r"(?:that\s+)?(?:start|begin|starting|beginning)\s+with\s+(?:the\s+)?"
        r"(?:letter\s+|prefix\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:words?|suggestions?|completions?)\s+(?:starting|beginning|that start|that begin)"
        r"\s+with\s+(?:the\s+)?(?:letter\s+|prefix\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(r"(?:auto)?complete\s+(?:the\s+)?(?:word|prefix)\s+(?P<target>.+)", re.I | re.S),
    re.compile(
        r"(?:words?|suggestions?)\s+(?:for|with)\s+the\s+prefix\s+(?P<target>.+)", re.I | re.S
    ),
)

_WIKI_CUE = re.compile(r"\bwikipedia\b", re.I)

_WIKI_TITLE = (
    re.compile(
        r"(?:which|what)\s+wikipedia\s+(?:articles?|pages?|entries)\s+(?:are\s+)?"
        r"(?:titled|named|called)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:list|show|find|get|give me)\s+(?:me\s+)?(?:the\s+)?(?:titles?|names?)\s+of\s+"
        r"wikipedia\s+(?:articles?|pages?|entries)\s+(?:about|on|for|matching|containing)\s+"
        r"(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:list|show|find|get|give me)\s+(?:me\s+)?(?:all\s+)?(?:the\s+)?wikipedia\s+"
        r"(?:articles?|pages?|entries)\s+(?:about|on|for|titled|named|called|starting with|"
        r"beginning with)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"wikipedia\s+(?:articles?|pages?|entries)\s+(?:about|on|for|titled|named|called|"
        r"starting with|beginning with)\s+(?P<target>.+)",
        re.I | re.S,
    ),
)

_WIKI_SUMMARY = (
    re.compile(
        r"(?:summari[sz]e|summary of|(?:give|show) me (?:a |the )?summary of|short summary of)\s+"
        r"(?:the\s+)?wikipedia\s+(?:article|page|entry)\s+"
        r"(?:on|about|for|titled|called|named)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"what\s+(?:is|does)\s+the\s+wikipedia\s+(?:article|page|entry)\s+"
        r"(?:on|about|for|titled|called|named)\s+(?P<target>.+?)"
        r"(?:\s+(?:say|tell me|tell us|cover|discuss|describe))?",
        re.I | re.S,
    ),
    re.compile(
        r"(?:show|get|read|open|fetch|give me)\s+(?:me\s+)?(?:the\s+)?wikipedia\s+"
        r"(?:article|page|entry|summary|intro(?:duction)?)\s+"
        r"(?:on|about|for|of|titled|called|named)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"what\s+(?:does|do)\s+wikipedia\s+(?:say|tell me|have)\s+(?:about|on)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"wikipedia\s+(?:entry|article|page|summary)\s+(?:for|on|about|of)\s+(?P<target>.+)",
        re.I | re.S,
    ),
)
_WIKI_TITLED = re.compile(r"\b(?:titled|called|named)\b", re.I)

_CREATURE_CUE = re.compile(r"\b(?:pok[e\u00e9]mon|pok[e\u00e9]dex|pokeapi)\b", re.I)
# Without the word "Pokemon" in the question, only a creature-shaped frame over a
# capitalized name identifies a species record. Everything else stays ambiguous.
_CREATURE_STRICT = (
    re.compile(
        r"(?P<target>.+?)['\u2019]s\s+(?:types?|abilit(?:y|ies)|stats?|moves?|evolutions?|"
        r"pok[e\u00e9]dex\s+entry)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:what|which)\s+(?:are|is)\s+(?P<target>.+?)"
        r"['\u2019]s\s+(?:types?|abilit(?:y|ies)|stats?|moves?)",
        re.I | re.S,
    ),
)
_CREATURE = (
    re.compile(
        r"what\s+(?:types?|abilit(?:y|ies)|stats?|height|weight|moves?|number|evolutions?|"
        r"pok[e\u00e9]dex\s+entry|entries)\s+(?:is|are)\s+(?:the\s+)?"
        r"(?:pok[e\u00e9]mon\s+|creature\s+)?(?:called\s+|named\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:what|which)\s+(?:types?|abilit(?:y|ies)|moves?)\s+(?:does|do|has|have)\s+"
        r"(?:the\s+)?(?:pok[e\u00e9]mon\s+)?(?P<target>.+?)\s+have",
        re.I | re.S,
    ),
    re.compile(
        r"how\s+(?:tall|heavy|big)\s+is\s+(?:the\s+)?(?:pok[e\u00e9]mon\s+)?(?:called\s+)?"
        r"(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:show|get|read|find|give me|look up)\s+(?:me\s+)?(?:the\s+)?"
        r"(?:pok[e\u00e9]dex|pok[e\u00e9]mon)\s+(?:entry|record|data|page|stats?|details|card)\s+"
        r"(?:for|about|of)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:pok[e\u00e9]dex|pok[e\u00e9]mon)\s+(?:entry|record|data|page|stats?|details)\s+"
        r"(?:for|about|of)\s+(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"(?P<target>.+?)['\u2019]s\s+(?:types?|abilit(?:y|ies)|stats?|height|weight|moves?|"
        r"evolutions?|number|pok[e\u00e9]dex\s+entry)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:what|which)\s+(?:are|is)\s+(?P<target>.+?)"
        r"['\u2019]s\s+(?:types?|abilit(?:y|ies)|stats?|height|weight|moves?|evolutions?|number)",
        re.I | re.S,
    ),
    re.compile(
        r"(?:tell me about|describe)\s+(?:the\s+)?pok[e\u00e9]mon\s+"
        r"(?:called\s+|named\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
    re.compile(
        r"what\s+(?:is|are)\s+(?:a|an|the)\s+pok[e\u00e9]mon\s+(?:called\s+|named\s+)?(?P<target>.+)",
        re.I | re.S,
    ),
)


def _clean(value: str) -> str:
    """Keep the requested spelling; drop only the frame's own punctuation."""
    text = _SPACES.sub(" ", value.strip())
    stripped = text.strip(_QUOTES).strip()
    stripped = _QUESTION_TAIL.sub("", stripped)
    return stripped.strip(_QUOTES).strip()


def _acceptable(target: str, *, words: int, letters: int) -> bool:
    folded = target.casefold()
    if not target or folded in _NON_TARGETS or len(target) > letters:
        return False
    if not any(character.isalpha() for character in target):
        return False
    return len(target.split()) <= words


def _match(patterns: tuple[re.Pattern[str], ...], body: str) -> str | None:
    for pattern in patterns:
        found = pattern.fullmatch(body)
        if found is not None:
            return _clean(found["target"])
    return None


def _proper(target: str) -> bool:
    parts = target.split()
    return bool(parts) and len(parts) <= 2 and all(part[:1].isupper() for part in parts)


def _definition(body: str) -> WordQuery | None:
    target = _match(_DEFINITION, body)
    if target is None or not _acceptable(target, words=6, letters=64):
        return None
    if _CLAUSE.search(target) or _ARTICLE_START.match(target):
        return None
    return WordQuery(
        lookup="definition",
        target=target,
        subject=target,
        unique=True,
        calls=[call("dictionaryapi", "entries.get", word=target)],
        scope=f"Dictionary entries for the English word {target!r}",
    )


def _rhyme(body: str) -> WordQuery | None:
    target = _match(_RHYME, body)
    if target is None or not _acceptable(target, words=2, letters=64):
        return None
    return WordQuery(
        lookup="rhyme",
        target=target,
        subject=target,
        calls=[call("datamuse", "words.rhymes", word=target, limit=20)],
        scope=f"Words rhyming with {target!r} in the Datamuse word index",
    )


def _prefix(body: str) -> WordQuery | None:
    found = _match(_PREFIX, body)
    if found is None:
        return None
    target = _clean(_LETTER_CUE.sub("", found))
    if not target.isalpha() or not 1 <= len(target) <= 24:
        return None
    return WordQuery(
        lookup="prefix",
        target=target,
        subject=target,
        calls=[call("datamuse", "words.suggestions", prefix=target, limit=20)],
        scope=f"Words beginning with the letters {target!r}",
    )


def _wikipedia(body: str) -> WordQuery | None:
    if not _WIKI_CUE.search(body):
        return None
    title = _match(_WIKI_TITLE, body)
    if title is not None:
        if not _acceptable(title, words=8, letters=120):
            return None
        return WordQuery(
            lookup="title",
            target=title,
            subject=title,
            calls=[call("wikipedia", "pages.search", query=title, limit=10)],
            scope=f"Wikipedia page titles matching {title!r}",
        )
    summary = _match(_WIKI_SUMMARY, body)
    if summary is None or not _acceptable(summary, words=8, letters=120):
        return None
    if _WIKI_TITLED.search(body):
        calls = [call("wikipedia", "pages.get", title=summary, summary_only=True)]
        scope = f"The Wikipedia page titled {summary!r} and its lead extract"
    else:
        calls = [call("wikipedia", "pages.search", query=summary, limit=3)]
        scope = f"Wikipedia lead extracts for the page best matching {summary!r}"
    return WordQuery(lookup="summary", target=summary, subject=summary, calls=calls, scope=scope)


def _creature(body: str) -> WordQuery | None:
    cued = _CREATURE_CUE.search(body) is not None
    for pattern in _CREATURE if cued else _CREATURE_STRICT:
        found = pattern.fullmatch(body)
        if found is None:
            continue
        target = _clean(found["target"])
        if cued or _proper(target):
            if _acceptable(target, words=3, letters=40):
                return WordQuery(
                    lookup="creature",
                    target=target,
                    subject=target,
                    unique=True,
                    calls=[call("pokeapi", "pokemon.get", name=target)],
                    scope=f"The PokéAPI species record for {target!r}",
                )
    return None


def interpret(question: str) -> Route | None:
    """Return a strongly identified word or encyclopedia lookup, else ``None``."""
    if _CREATIVE_START.match(question) or _CREATIVE_WORK.search(question):
        return None
    body = _QUESTION_TAIL.sub("", _SPACES.sub(" ", question.strip()))
    if len(body) < 4:
        return None
    for handler in (_definition, _rhyme, _prefix, _wikipedia, _creature):
        route = handler(body)
        if route is not None:
            return route
    return None
