"""Recover unnamed software projects from registry search and published descriptions."""

from __future__ import annotations

import re
from typing import Literal

from pergamon.intents import Route, call, software_media
from pergamon.questions import Row
from pergamon.run import Pick, Run


class PackageClue(Route):
    registry: Literal["pypi", "crates", "rubygems", "npmjs", "packagist"]
    phrase: str
    blend: tuple[str, str] | None = None


def _words(text: str) -> set[str]:
    """Compare stems for inflected topic words across lookup and description."""
    terms = set()
    for word in re.findall("[a-z0-9]{3,}", text.lower()):
        if word.endswith("ing") and len(word) >= 6:
            word = word[:-3]
            if word[-1] == word[-2]:
                word = word[:-1]
        elif word.endswith("ies") and len(word) > 4:
            word = word[:-3] + "y"
        elif not word.endswith(("ss", "us", "is")) and len(word) > 3:
            word = word.removesuffix("s")
        terms.add(word)
    return terms


def _quoted(text: str) -> list[str]:
    return re.findall(r"""(?<!\w)["'“‘]([\w -]{2,100})["'”’](?!\w)""", text)


def interpret(question: str) -> PackageClue | None:
    if not software_media.wants_package_suggestion(question):
        return None
    choices = software_media._ecosystems(question)
    if len(choices) != 1:
        return None
    ecosystem = choices[0]
    text = question.casefold()
    quoted = _quoted(text)
    if (
        ecosystem == "node"
        and len(quoted) == 2
        and re.search(r"\b(?:combin\w*|fus\w+|blend\w+|merg\w+|portmanteau)\b", text)
    ):
        first, second = quoted
        if all(re.fullmatch("[a-z]{3,30}", part) for part in quoted):
            return PackageClue(
                calls=[call("npmjs", "packages.search", query=first[:2], limit=20)],
                registry="npmjs",
                blend=(first, second),
                phrase=" ".join(quoted),
                scope="Package name fragments checked against npm package families",
            )

    if ecosystem == "ruby" and len(quoted) == 1 and " " in quoted[0]:
        return PackageClue(
            calls=[call("rubygems", "gems.search", query=quoted[0])],
            phrase=quoted[0],
            registry="rubygems",
            scope="Exact phrase in a gem's published description",
        )
    if ecosystem == "python" and (
        topic := re.search(
            r"\b(?:doing|for|supports?|handles?) (?:any |a )?([\w-]+(?: [\w-]+){0,3}?)"
            r"(?: work)? (?:in|using|with) python\b",
            text,
        )
    ):
        phrase = topic[1]
        return PackageClue(
            calls=[call("wikipedia", "pages.search", query=f"Python {phrase}", limit=8)],
            phrase=phrase,
            registry="pypi",
            scope="Project descriptions cross-checked against the Python package index",
        )
    if ecosystem == "node" and (
        topic := re.search(
            r"\b([\w-]+ (?:framework|parser|bundler|compiler|middleware|renderer|client|server))\b",
            text,
        )
    ):
        return PackageClue(
            calls=[call("npmjs", "packages.search", query=topic[1], limit=15)],
            phrase=topic[1],
            registry="npmjs",
            scope="npm descriptions and homepage",
        )
    if ecosystem == "rust" and (topic := re.search(r"\b([a-z-]{4,30}) crate\b", text)):
        if topic[1] in ("rust", "cargo", "this", "that", "which", "some"):
            return None
        return PackageClue(
            calls=[call("crates", "crates.search", query=topic[1], sort="downloads", limit=20)],
            phrase=topic[1],
            registry="crates",
            scope="Crates sorted by total downloads with a matching description",
        )
    if ecosystem == "php" and (
        topic := re.search(
            r"\bfor (?:application |web |server )?([a-z-]{3,40})(?:,| in| with) php\b", text
        )
    ):
        return PackageClue(
            calls=[call("packagist", "packages.search", query=topic[1], limit=10)],
            phrase=topic[1],
            registry="packagist",
            scope="PHP implementations matching the topic in Packagist",
        )
    return None


def _summary(p: Pick) -> str:
    return str(p.record.facts.get("summary") or "").casefold()


def _downloads(p: Pick) -> int:
    count = p.record.facts.get("downloads")
    if isinstance(count, dict):
        count = count.get("monthly")
    return count if type(count) is int else -1


async def _blend(run: Run, clue: PackageClue, picks: list[Pick]) -> list[Row]:
    assert clue.blend
    start, tail = clue.blend
    families: dict[str, Pick] = {}
    for p in picks:
        # Subpackages are discovery hints only. Confirm the root's own registry record.
        name = p.record.title.partition(".")[0]
        if name.endswith(tail) and name[: -len(tail)] in (start, start[:-1]):
            families.setdefault(name, p)
    if len(families) != 1:
        run.note("The fragments did not resolve to one catalog name.", incomplete=True)
        return []
    name, reference = next(iter(families.items()))
    for p in await run.read(
        call("npmjs", "packages.search", query=name, limit=5), 5, columns=("downloads",)
    ):
        if p.record.title == name:
            row = p.row()
            row.fields["name_clue"] = reference.fact("title")
            run.note("Package spelling verified. Name origin remains unknown.")
            return [row]
    return []


async def collect(run: Run, route: PackageClue) -> list[Row]:
    picks = (await run.read_many(route.calls, 20, columns=("downloads",)))[0]
    if route.blend:
        return await _blend(run, route, picks)
    words = _words(route.phrase)
    if route.registry == "pypi":
        projects = [
            p
            for p in picks
            if re.fullmatch(r"[\w.-]+", p.record.title, re.ASCII)
            and "python" in _summary(p)
            and words <= _words(_summary(p))
        ]
        if len(projects) != 1:
            run.note("No unique project description. Specify the project name.", incomplete=True)
            return []
        page = projects[0]
        registry = await run.read(
            call("pypi", "packages.get", project=page.record.title.lower()), 1
        )
        if (
            registry
            and registry[0].record.title.casefold() == page.record.title.casefold()
            and words.intersection(_words(_summary(registry[0])))
        ):
            row = registry[0].row()
            row.fields.update({"reference_" + k: cell for k, cell in page.row().fields.items()})
            run.note("The public description and project index agree on this name and topic.")
            return [row]
        run.note("The Python package index did not confirm this project.", incomplete=True)
        return []
    matches = [p for p in picks if words and words <= _words(_summary(p))]
    if route.registry == "rubygems":
        matches = [p for p in matches if route.phrase in _summary(p)]
    if route.registry == "packagist":
        matches = [
            p for p in matches if not re.search(r"\b(?:interface|bundle|bridge)\b", _summary(p))
        ]
    if not matches:
        run.note("No registry description supported the package clues.", incomplete=True)
        return []
    ordered = sorted(matches, key=_downloads, reverse=True)
    if len(ordered) > 1 and _downloads(ordered[0]) == _downloads(ordered[1]):
        run.note("Several projects match the supplied clues.", incomplete=True)
        return []
    pick = ordered[0]
    run.note(
        "Selected by description and downloads on the retrieved page. Registry downloads "
        "include automated installs and cannot establish market share."
    )
    result = pick.row()
    if route.registry == "npmjs":
        if not re.fullmatch(r"(?:@[\w.-]+/)?[\w.-]+", pick.record.title, re.ASCII):
            result.gaps["homepage"] = "No valid registry package name."
            return [result]
        details = await run.read(call("npmjs", "packages.get", package=pick.record.title), 1)
        if not details or details[0].record.id != pick.record.id:
            result.gaps["homepage"] = "The registry could not confirm this package's homepage."
        else:
            result = details[0].row()
            result.fields["catalog_url"] = pick.fact("url")
            if pick.record.facts.get("downloads"):
                result.fields["downloads"] = pick.fact("facts.downloads")
    return [result]
