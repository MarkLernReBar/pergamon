"""Read the requested word, page section or book edition with localized evidence."""

from __future__ import annotations

import re

from pergamon.intents.words import WordQuery
from pergamon.questions import Row
from pergamon.run import Pick, Run


def _normalize(value: str) -> str:
    return " ".join(re.findall(r"\w+", value.casefold()))


async def _editions(run: Run, route: WordQuery, size: int) -> list[Pick]:
    direct = await run.read(route.calls[0], size)
    title = _normalize(route.target)
    found = [
        p
        for p in direct
        if _normalize(p.record.title) == title
        and p.record.facts.get("media_type") == "Text"
        and (p.record.url or p.record.facts.get("epub"))
    ]
    if found:
        run.note("These are catalog links. Check the edition and its rights in your jurisdiction.")
        return found
    if not run.remaining:
        run.note(
            "The catalog did not confirm a text edition within the call budget.", incomplete=True
        )
        return []
    archived = await run.read(route.alternatives[0], min(size, 5), columns=("collection",))
    matches = [
        p
        for p in archived
        if _normalize(p.record.title) == title
        and p.record.facts.get("collection") == "gutenberg"
        and p.record.facts.get("document_type") == "texts"
    ]
    run.note(
        "The primary catalog did not confirm availability. A matching archived text "
        "does not establish current download access.",
        incomplete=True,
    )
    return matches


async def collect(run: Run, route: WordQuery) -> list[Row]:
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    if route.lookup == "ebook":
        return [p.row() for p in await _editions(run, route, size)]
    columns: tuple[str, ...] = ()
    if route.lookup == "history":
        columns = ("history_excerpt",)
    if route.lookup == "creature" and re.search(r"\bmoves?\b", run.request.question, re.I):
        columns = ("moves",)
    records = await run.read(route.calls[0], size, columns=columns)
    if route.lookup == "prefix":
        records = [
            p for p in records if p.record.title.casefold().startswith(route.target.casefold())
        ]
        run.note(
            "The publisher ranks suggestions. No frequency threshold was applied."
        )
    if route.lookup == "summary" and route.calls[0].capability == "pages.search":
        exact = [r for r in records if _normalize(r.record.title) == _normalize(route.target)]
        if len(exact) == 1:
            records = exact
        elif len(records) > 1:
            run.note("Several encyclopedia pages may fit. Confirm the title.", incomplete=True)
    if route.lookup == "definition":
        records = [p for p in records if _normalize(p.record.title) == _normalize(route.target)]
        if len(records) > 1:
            run.note("The publisher lists several entries for this spelling.")
    rows = []
    for p in records:
        row = p.row()
        if route.lookup == "history" and "history_excerpt" not in row.fields:
            row.gaps["history_excerpt"] = (
                "The page does not expose a separately labeled history section."
            )
        if route.lookup == "definition" and not p.record.facts.get("meanings"):
            row.gaps["meanings"] = "No definition was returned for this entry."
        if route.lookup == "summary" and "summary" not in row.fields:
            row.gaps["summary"] = "The encyclopedia did not return a lead extract."
        if route.lookup == "creature":
            if _normalize(p.record.title) != _normalize(route.target):
                run.note("The returned record differs from the requested name.", incomplete=True)
                continue
            for stem, key in (
                ("types?", "types"),
                ("abilit(?:y|ies)", "abilities"),
                ("stats?", "stats"),
                ("moves?", "moves"),
                ("evolutions?", "evolutions"),
                ("height|tall", "height_dm"),
                ("weight|heavy", "weight_hg"),
            ):
                if re.search(rf"\b(?:{stem})\b", run.request.question, re.I) and (
                    key not in row.fields or key in p.record.shortened
                ):
                    row.gaps[key] = "The complete requested field was not returned."
        if p.record.shortened:
            run.note("Some fields are excerpted. The source record lists them in shortened.")
        rows.append(row)
    return rows
