"""Case-insensitive, whitespace-normalized phrase search over job descriptions.

Hiring boards publish full posting text with unpredictable casing, line breaks and
HTML remnants. A phrase filter must therefore compare normalized text while the
evidence it reports stays verbatim, so a reader can check the quote against the
publisher. Matching folds each character individually and remembers where it came
from, which keeps the reported excerpt exact even when casefolding changes length.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import NamedTuple

_RADIUS = 70


class DescriptionSearch(NamedTuple):
    """The outcome of searching one description for one phrase."""

    excerpt: str | None
    """Verbatim text around the first match, ellipses marking cut ends."""

    searchable: bool
    """Whether a description was present to search at all."""


def _fold(text: str) -> tuple[str, list[int]]:
    """Casefold text, collapsing whitespace runs, and keep each character's origin."""
    folded: list[str] = []
    origins: list[int] = []
    for index, char in enumerate(text):
        if char.isspace():
            if folded and folded[-1] != " ":
                folded.append(" ")
                origins.append(index)
            continue
        for form in char.casefold():
            folded.append(form)
            origins.append(index)
    return "".join(folded), origins


def _word_start(text: str, index: int) -> int:
    """Move a cut that lands inside a word to the start of the next whole word."""
    if index <= 0 or index >= len(text) or text[index - 1].isspace() or text[index].isspace():
        return index
    while index < len(text) and not text[index].isspace():
        index += 1
    while index < len(text) and text[index].isspace():
        index += 1
    return index


def _word_end(text: str, index: int) -> int:
    """Move a cut that lands inside a word back to the end of the previous whole word."""
    if index <= 0 or index >= len(text) or text[index - 1].isspace() or text[index].isspace():
        return index
    while index > 0 and not text[index - 1].isspace():
        index -= 1
    return index


def _excerpt(text: str, start: int, end: int) -> str:
    lo = max(0, start - _RADIUS)
    hi = min(len(text), end + _RADIUS)
    if lo > 0:
        lo = min(start, _word_start(text, lo))
    if hi < len(text):
        hi = max(end, _word_end(text, hi))
    body = text[lo:hi].strip() or text[start:end]
    if lo > 0:
        body = f"…{body}"
    if hi < len(text):
        body = f"{body}…"
    return body


def search_description(description: object, phrase: str) -> DescriptionSearch:
    """Search one description for a phrase and quote the first match verbatim."""
    if not isinstance(description, str) or not description.strip():
        return DescriptionSearch(excerpt=None, searchable=False)
    return DescriptionSearch(excerpt=next(excerpts(description, phrase), None), searchable=True)


def excerpts(text: str, phrase: str) -> Iterator[str]:
    """Keep later occurrences when different requirements share a page."""
    folded, origins = _fold(text)
    needle = " ".join(phrase.split()).casefold()
    if not needle:
        return
    start = 0
    while (at := folded.find(needle, start)) >= 0:
        start = at + len(needle)
        yield _excerpt(text, origins[at], origins[start - 1] + 1)
