"""Resolve a bibliographic question against identifiers and published metadata."""

from __future__ import annotations

import html
import re
import unicodedata

from pydantic import Field

from pergamon.intents import Route, call, collections
from pergamon.questions import Link, Row
from pergamon.research import RecordCall, canonical_doi
from pergamon.run import Pick, Run

_BYLINE = re.compile(r"\b(?:[A-Z][\w-]+\s+)?([A-Z][\w-]+)(?:\s+and\s+([A-Z][\w-]+))?['’]s\b")
_QUOTED = re.compile(r"""(?<!\w)["'“‘]([^"'”’\n]{4,120})["'”’](?!\w)""")
_AUTHOR = re.compile(r"\bby\s+((?:[A-Z][\w.-]+(?:\s+(?:and\s+)?(?=[A-Z]))?){1,6})")
_YEAR = re.compile(r"\b(?:18|19|20)\d\d\b")
_CITATION = re.compile(r"\b(?:citation classic|(?:highly|most|frequently)[- ]cited)\b", re.I)


class PaperRoute(Route):
    doi: str | None = None
    authors: list[str] = Field(default_factory=list)
    cited: bool = False


def _words(text: str) -> list[str]:
    value = unicodedata.normalize("NFKC", html.unescape(text)).casefold()
    return re.findall(r"\w+", value)


def _exact(item: RecordCall, doi: str) -> RecordCall:
    return item.model_copy(update={"require_doi": doi})


def exact(route: Route, doi: str) -> PaperRoute:
    return PaperRoute(
        **{
            **route.model_dump(),
            "calls": [_exact(c, doi) for c in route.calls],
            "alternatives": [_exact(c, doi) for c in route.alternatives],
        },
        doi=doi,
    )


def interpret(text: str) -> Route | None:
    if doi := collections._doi(text):
        route = collections.interpret(text)
        if route and route.calls and route.kind in ("dataset", "papers"):
            # Registry dates describe the registered edition, not every index entry.
            # Read both when asked to cross-check or to supply an index-specific field.
            if (
                len(route.calls) > 1
                and route.calls[0].provider in {"datacite", "crossref"}
                and re.search(r"\b(?:journal|registration|register(?:ed)? title)\b", text, re.I)
                and not re.search(
                    r"\b(?:indices|index(?:es|ed)?|work id|compare|verify|corroborate|"
                    r"cross[- ]?check|sources|both|citations?|agreement|disagree\w*)\b",
                    text,
                    re.I,
                )
            ):
                route = route.model_copy(
                    update={
                        "scope": "DOI registration metadata for the requested publication",
                        "alternatives": route.calls[1:] + route.alternatives,
                        "calls": route.calls[:1],
                    }
                )
            return exact(route, doi)
        return route
    if not re.search(r"\b(?:journal|article|PMID|DOI|paper|proceedings)\b", text, re.I):
        return None
    if re.search(r"\bPMID\b(?!\s*[:#]?\s*\d)", text, re.I) and (year := _YEAR.search(text)):
        if authors := _BYLINE.search(text):
            names = [n for n in authors.groups() if n]
            query = " AND ".join([*(n + "[Author]" for n in names), year[0] + "[dp]"])
            return PaperRoute(
                calls=[call("pubmed", "articles.search", query=query, limit=20)],
                kind="papers",
                authors=names,
                cited=bool(_CITATION.search(text)),
                scope="PubMed author and year search, checked against the paper's title",
            )
    if not re.search(r"\bjournal\b", text, re.I) or not (by := _AUTHOR.search(text)):
        return None
    names = [part.split()[-1] for part in by[1].strip().split(" and ")]
    if title := _QUOTED.search(text):
        subject = title[1]
    elif phrase := re.search(r"\b(?:introduced|proposed)\s+([^,;?.]{4,100})", text, re.I):
        subject = phrase[1]
    else:
        return None
    return PaperRoute(
        calls=[
            call(
                "crossref",
                "works.search",
                query=" ".join([subject, *names]),
                filter="type:journal-article",
                limit=10,
            )
        ],
        kind="papers",
        subject=subject,
        authors=names,
        scope="Journal articles matching the title and named authors",
    )


def _combine(row: Row, pick: Pick, name: str, reason: str) -> None:
    other = pick.row()
    row.fields.update({f"{name}_{k}": cell for k, cell in other.fields.items()})
    row.links[name] = Link(
        status="match", reason=reason, fields=["identifiers", f"{name}_identifiers"]
    )
    lead = row.fields["title"]
    if _words(str(lead.value)) != _words(pick.record.title):
        row.conflicts.setdefault("title", [lead]).append(other.fields["title"])
    for field in ("published_at", "venue"):
        if field in row.fields and field in other.fields:
            original, additional = row.fields[field], other.fields[field]
            if _words(str(original.value)) != _words(str(additional.value)):
                row.conflicts.setdefault(field, [original]).append(additional)


async def _by_doi(run: Run, route: PaperRoute, doi: str) -> list[Row]:
    pages = await run.read_many(
        route.calls, 3, columns=("published-print", "published-online", "issued", "publicationYear")
    )
    if not any(pages):
        for alternative in route.alternatives:
            if page := await run.read(alternative, 1):
                pages = [page]
                run.note(f"Only {alternative.provider} returned this DOI.")
                break
    records = [
        p
        for group in pages
        for p in group
        if canonical_doi(p.record.identifiers.get("doi", "")) == doi
    ]
    if not records:
        return []
    primary = records[0]
    row = primary.row()
    row.key = "doi:" + doi
    providers = {run.report.sources[primary.source].call.provider}
    for pick in records[1:]:
        name = run.report.sources[pick.source].call.provider
        if name in providers:
            run.note("One publisher has several records with this DOI.", incomplete=True)
            continue
        providers.add(name)
        _combine(row, pick, name, "Both records report the same canonical DOI.")
    if primary.record.facts.get("publicationYear"):
        run.note(
            "The registry supplies a publication year only. Ignore the normalized month and day."
        )
    if primary.record.facts.get("issued") or primary.record.facts.get("published-print"):
        run.note(
            "Check date-parts. Missing month and day default to 1 in published_at."
        )
    if not all(pages):
        run.note("Only indexes returning the requested DOI are represented.")
    if re.search(r"\b(?:work id|openalex)\b", run.request.question, re.I) and not any(
        p.record.identifiers.get("openalex") for p in records
    ):
        row.gaps["work_id"] = "No OpenAlex work ID was verified."
    if re.search(r"\b(?:pubmed|pmid)\b", run.request.question, re.I) and not any(
        p.record.identifiers.get("pmid") for p in records
    ):
        row.gaps["pmid"] = "No PubMed identifier was verified."
    if row.conflicts:
        run.note(
            "Indexes can report different editions, issue dates or online publication dates. "
            "Use the named source for each field."
        )
    return [row]


def _candidates(run: Run, picks: list[Pick]) -> list[Row]:
    run.note("Several papers fit this citation. Specify a title or identifier.", incomplete=True)
    rows = [p.row() for p in picks]
    for row in rows:
        for cell in row.fields.values():
            cell.confidence = "candidate"
    return rows[: run.request.limit or 10]


async def _most_cited(run: Run, picks: list[Pick]) -> Row | None:
    """Compare publication counts only within the retrieved, disambiguated group."""
    if not picks or not run.remaining:
        return None
    by_pmid = {pick.record.identifiers.get("pmid", ""): pick for pick in picks}
    if len(by_pmid) != len(picks) or not all(k.isdecimal() for k in by_pmid):
        return None
    query = "(" + " OR ".join(f"EXT_ID:{k}" for k in by_pmid) + ") AND SRC:MED"
    counts = await run.read(
        call("europepmc", "articles.search", query=query, result_type="lite", limit=len(picks)),
        len(picks),
        columns=("citedByCount",),
    )
    measured: dict[str, tuple[int, Pick]] = {}
    for candidate in counts:
        pmid = candidate.record.identifiers.get("MED", "")
        value = candidate.record.facts.get("citedByCount")
        if pmid in by_pmid and type(value) is int and value >= 0:
            measured[pmid] = (value, candidate)
    if measured.keys() != by_pmid.keys():
        return None
    maximum = max(n for n, _ in measured.values())
    best = [k for k, (n, _) in measured.items() if n == maximum]
    if len(best) != 1 or not maximum:
        return None
    row = by_pmid[best[0]].row()
    _combine(row, measured[best[0]][1], "europepmc", "Both records report the same PMID.")
    run.note("Highest Europe PMC citation count among the matching records on this page.")
    return row


async def collect(run: Run, route: PaperRoute) -> list[Row]:
    if route.doi:
        return await _by_doi(run, route, route.doi)
    matches: list[Pick] = []
    target = _words(route.subject or "")
    for p in (await run.read_many(route.calls, 20))[0]:
        authors = p.record.facts.get("authors")
        if not isinstance(authors, list) or not all(
            any(name.casefold() in _words(str(a)) for a in authors) for name in route.authors
        ):
            continue
        title = _words(p.record.title)
        if target and title[: len(target)] != target:
            continue
        matches.append(p)
    if not matches:
        run.note("No title and author match on the checked publication page.")
        return []
    if len(matches) > 1 and route.cited:
        if row := await _most_cited(run, matches):
            return [row]
        return _candidates(run, matches)
    if len(matches) > 1:
        if target:
            matching = [m for m in matches if _words(m.record.title) == target]
            if matching:
                matches = matching
        else:
            tokens = set(_words(run.request.question)) - {
                "a",
                "an",
                "as",
                "of",
                "in",
                "the",
                "this",
                "and",
                "it",
                "for",
                "on",
                "to",
                "its",
            }
            scores = [len(tokens.intersection(_words(m.record.title))) for m in matches]
            matches = [p for p, score in zip(matches, scores, strict=True) if score == max(scores)]
    if len(matches) != 1:
        return _candidates(run, matches)
    return [matches[0].row()]
