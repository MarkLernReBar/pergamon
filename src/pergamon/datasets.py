"""Keep catalog matches, row reads and alternate search terms distinguishable."""

from __future__ import annotations

import re
import unicodedata

from pergamon.intents import call
from pergamon.intents.civic import CatalogRoute
from pergamon.questions import Row
from pergamon.research import RecordCall
from pergamon.run import Pick, Run

# Country is only a hint about a catalog's language. Check the actual metadata.
_LANGUAGES = {
    "France": "fr",
    "Spain": "es",
    "Italy": "it",
    "Germany": "de",
    "Austria": "de",
    "Portugal": "pt",
    "Brazil": "pt",
    "Mexico": "es",
    "Colombia": "es",
    "Chile": "es",
    "Netherlands": "nl",
    "Denmark": "da",
    "Norway": "no",
    "Sweden": "sv",
    "Poland": "pl",
}


def label_language(route: CatalogRoute) -> str | None:
    """Catalog searches can ask Wikidata for a local label after an empty page."""
    if not route.calls or route.calls[0].capability == "records.query":
        return None
    return _LANGUAGES.get(route.country)


def _text(value: str) -> str:
    value = unicodedata.normalize("NFKC", value).casefold()
    return " ".join(re.findall(r"\w+", value))


def _terms(value: str) -> set[str]:
    return {
        w.removesuffix("s") if len(w) > 3 else w
        for w in _text(value).split()
        if w not in {"for", "in", "on", "of", "to", "the", "and", "a"}
    }


def _contains(pick: Pick, phrase: str) -> bool:
    text = pick.record.title + " " + str(pick.record.facts.get("description") or "")
    terms = _terms(phrase)
    return bool(terms) and terms.issubset(_terms(text))


async def _local_term(run: Run, phrase: str, language: str) -> str | None:
    """One exact source label, with its original ID, can supply a local query term."""
    candidates = await run.read(
        call("wikidata", "entities.search", query=phrase, limit=5, language="en"), 5
    )
    ids = {
        p.record.identifiers.get("wikidata")
        for p in candidates
        if _text(p.record.title) == _text(phrase)
    }
    if not ids:
        return None
    if len(ids) + 1 > run.remaining:
        run.note("Too few calls remain to compare every label and retry the catalog.")
        return None
    requests = [
        call("wikidata", "entities.get", id=key, language=language)
        for key in ids
        if key and re.fullmatch(r"Q\d+", key)
    ]
    if len(requests) != len(ids):
        return None
    requests.sort(key=lambda c: str(c.options["id"]))
    labels: dict[str, str] = {}
    pages = await run.read_many(requests, 1)
    for req, page in zip(requests, pages, strict=True):
        key = str(req.options["id"])
        if len(page) != 1 or page[0].record.identifiers.get("wikidata") != key:
            return None
        label = page[0].record.title
        if label != key and re.fullmatch(r"[\w '’\-]{2,100}", label):
            labels.setdefault(label, key)
    if len(labels) != 1:
        run.note("No unique local label could be verified. Supply the publisher's search term.")
        return None
    value, key = next(iter(labels.items()))
    if _text(value) == _text(phrase):
        run.note("The local label repeats the original term. No second search was needed.")
        return None
    run.note(
        f"Retried the catalog with the {language} label {value!r} from Wikidata {key}. "
        "The label is a search hint. Check the publisher's description."
    )
    return value


async def _retry_search(run: Run, route: CatalogRoute, size: int) -> tuple[list[Pick], str]:
    search = route.calls[0]
    original = search.options.get("query")
    if (
        not isinstance(original, str)
        or not run.remaining
        or not run.report.sources
        or run.report.sources[-1].status != "empty"
    ):
        return [], ""
    alternate = None
    if language := label_language(route):
        if run.remaining < 3:
            run.note("Too few calls remain to check a local label and retry the catalog.")
        elif re.fullmatch(r"[\w '’\-]{2,100}", original):
            alternate = await _local_term(run, original, language)
    elif len(original.split()) > 1:
        # A plural head noun can find relevant catalog titles missed by phrase search.
        noun = original.split()[-1]
        if re.fullmatch(r"[a-zA-Z]{3,}", noun):
            alternate = noun if noun.endswith("s") else noun + "s"
            run.note(f"The original phrase had no results. Also searched for {alternate!r}.")
    if not alternate:
        return [], original
    query = search.model_copy(update={"options": {**search.options, "query": alternate}})
    return await run.read(query, size), alternate if language else original


def _candidates(run: Run, matches: list[Pick], reason: str) -> list[Row]:
    run.note(reason, incomplete=True)
    rows = [p.row() for p in matches]
    for row in rows:
        for cell in row.fields.values():
            cell.confidence = "candidate"
    return rows


async def collect(run: Run, route: CatalogRoute) -> list[Row]:
    request = route.calls[0]
    size = min(route.limit or run.request.limit or 5, run.request.limit or 200)
    if request.capability == "records.query":
        return [p.row() for p in await run.read(request, size)]
    topic = str(request.options.get("query") or "")
    window = max(size, 5) if route.read_rows else size
    records = await run.read(request, window)
    if not records:
        records, topic = await _retry_search(run, route, window)
    if not records:
        run.note("No catalog matches returned. Try the publisher's local terminology.")
        return []
    matches = [p for p in records if not topic or _contains(p, topic)]
    cursor = run.report.sources[records[-1].source].next_call
    if not matches and cursor and run.remaining:
        run.note("No visible match on the first page. Checked the next catalog page.")
        more_records = await run.read(cursor, window)
        matches = [p for p in more_records if _contains(p, topic)]
        records.extend(more_records)
    more = bool(run.report.sources[records[-1].source].next_call)
    if more:
        run.note("Only a bounded catalog window was checked. Continue with next_call.")
    if not matches:
        return _candidates(
            run,
            records[:size],
            "Review these candidates. The metadata does not verify all search terms.",
        )
    if len(matches) < len(records):
        run.note(
            f"Kept {len(matches)} of {len(records)} results whose visible metadata "
            "contains the requested terms. The remaining hits are in sources."
        )
    if not route.read_rows:
        return [p.row() for p in matches[:size]]
    exact = [p for p in matches if _text(p.record.title) == _text(topic)]
    if len(exact) == 1:
        chosen = exact[0]
    elif len(matches) == 1 and not more:
        chosen = matches[0]
    else:
        return _candidates(
            run,
            matches[:size],
            "Choose one dataset ID before reading rows. Multiple sources may match.",
        )
    if not chosen.record.detail:
        run.note("This catalog returned metadata only. No rows were read.", incomplete=True)
        return [chosen.row()]
    detail = RecordCall.model_validate(chosen.record.detail.model_dump())
    if (
        detail.provider != request.provider
        or detail.capability != "records.query"
        or (detail.options.get("dataset_id") != chosen.record.identifiers.get("dataset_id"))
    ):
        run.note("The publisher and row reference did not agree.", incomplete=True)
        return [chosen.row()]
    detail.options["limit"] = min(25, size)
    children = await run.read(detail, size)
    if not children:
        run.note("No usable rows were returned for this catalog match.", incomplete=True)
        return [chosen.row()]
    run.note("Rows come from the cited dataset ID in publisher order.")
    return [r.row() for r in children]
