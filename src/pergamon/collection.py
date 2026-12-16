"""Collect consecutive publisher pages of one typed workflow into one report.

The async runner owns execution, its publisher-page budget and its checkpoints.
These pure functions carry the two steps either side of one page run: decide the
next typed request from the pagination the publisher itself returned, and merge
the collected pages into one cited report without inventing publisher state.
"""

from __future__ import annotations

from typing import Literal, NamedTuple

from pydantic import ValidationError

from pergamon import erate, prospect
from pergamon.errors import InvalidOptions
from pergamon.providers.france_market import RESULT_WINDOW
from pergamon.questions import Coverage, Fact, Investigation, Row
from pergamon.research import RecordCall, SourceResult
from pergamon.workflow_models import (
    Erate,
    ErateInputs,
    LicenseInputs,
    Licenses,
    Market,
    MarketInputs,
    Prospect,
    ProspectInputs,
    Spending,
    SpendingInputs,
    WorkflowReport,
    WorkflowRequest,
    _Inputs,
    parse_workflow_request,
)

__all__ = ["combine", "next_request"]

# Workflows whose publishers continue by a numbered page or offset, with the one
# capability whose result defines a page. Other workflows stay single results.
_PAGED: dict[str, tuple[str, str]] = {
    "market": ("fr-recherche-entreprises", "companies.market"),
    "spending": ("usaspending", "awards.search"),
    "licenses": ("business-licenses", "businesses.search"),
}

# The typed input field one page advances, per workflow.
_PAGE_FIELD: dict[str, str] = {
    "erate": "page",
    "prospect": "page",
    "market": "page",
    "spending": "page",
    "licenses": "offset",
}

# run.py notes a spent call budget in coverage limitations with this phrase.
_BUDGET_NOTE = "Call budget reached"

_Status = Literal["complete", "partial", "failed", "empty"]
_Cell = tuple[object, str, str, str]
_Content = tuple[dict[str, _Cell], dict[str, str], dict[str, str], dict[str, list[_Cell]]]


class _Step(NamedTuple):
    """A numbered advance: the input field, the page just read, the page offered."""

    field: str
    current: int
    confirmed: int


class _Collected(NamedTuple):
    coverage: Coverage
    budgets: int
    drift: bool


def next_request(reports: list[WorkflowReport]) -> WorkflowRequest | None:
    """The typed request for the page after these, from the publisher's own cursor.

    Accepts a nonempty list of consecutive pages from one typed workflow. Returns
    None when the publisher ended the result set, when the last page keeps a
    failed or incomplete source read, when no continuation is defined for the
    workflow, or when the next page would pass the workflow's schema bound. A
    failure is never skipped: re-run the affected page before collecting further.
    """
    pages = _checked(reports)
    following, _stop = _continuation(pages)
    return following


def combine(reports: list[WorkflowReport]) -> WorkflowReport:
    """Merge consecutive pages of one workflow into one cited report.

    Rows merge by stable key with every field and conflict citation remapped to
    the concatenated sources; gaps, links and failed reads are preserved, and
    repeated or contradictory rows are flagged. The merged report keeps the
    first page's recipe and never invents a snapshot: compare separate pages.
    """
    pages = [page.revalidated() for page in _checked(reports)]
    first = pages[0]
    following, stop = _continuation(pages)
    problems: list[str] = []
    rows, problems = _merged_rows(pages, problems)
    sources = [source for page in pages for source in page.sources]
    failures = [
        (position, source)
        for position, page in enumerate(pages, start=1)
        for source in page.sources
        if source.error or source.incomplete
    ]
    collected = _merged_coverage(pages, rows, following, stop, failures, problems)
    status = _merged_status(pages, rows, following, stop, failures, problems)
    if status == "complete" and (collected.drift or collected.budgets):
        status = "partial"
    guidance = _guidance(
        pages, rows, sources, status, following, stop, failures, collected, problems
    )
    snapshot = first.snapshot.model_copy(deep=True) if len(pages) == 1 and first.snapshot else None
    if snapshot and snapshot.exhaustive and status == "partial":
        snapshot = snapshot.model_copy(update={"exhaustive": False})
    return WorkflowReport.model_validate(
        {
            "status": status,
            "guidance": guidance,
            "calls": [call.model_copy(deep=True) for call in first.calls],
            "alternatives": [call.model_copy(deep=True) for call in first.alternatives],
            "conditional": list(first.conditional),
            "sources": [source.model_dump() for source in sources],
            "rows": rows,
            "coverage": collected.coverage,
            "snapshot": snapshot,
            "changes": (
                first.changes.model_copy(deep=True) if len(pages) == 1 and first.changes else None
            ),
            "recipe": first.recipe.model_copy(deep=True),
        }
    )


def _checked(reports: list[WorkflowReport]) -> list[WorkflowReport]:
    """Validate the collection contract: one workflow, one limit, consecutive pages."""
    if not reports:
        raise InvalidOptions("Collect at least one finished workflow page.")
    first = reports[0]
    workflow = first.recipe.workflow
    limit = first.recipe.limit
    page_field = _PAGE_FIELD.get(workflow) if _has_pages(first.recipe) else None
    origin: dict[str, object] | None = None
    hashes: set[str] = set()
    previous: int | None = None
    for position, report in enumerate(reports, start=1):
        recipe = report.recipe
        if recipe.workflow != workflow or recipe.limit != limit:
            raise InvalidOptions("Collected pages must come from one workflow and one limit.")
        if report.status == "preview":
            raise InvalidOptions("Collect finished pages; a preview carries no evidence.")
        inputs = recipe.inputs.model_dump()
        if page_field is None:
            if position > 1:
                raise InvalidOptions(f"The {workflow} workflow has no numbered pages to collect.")
        else:
            current = inputs.pop(page_field)
            if not isinstance(current, int) or isinstance(current, bool):
                raise InvalidOptions(f"The {workflow} page is not a number: {current!r}")
            if origin is None:
                origin = inputs
            elif inputs != origin:
                raise InvalidOptions("Collected pages must share the workflow query.")
            # One page advances by one numbered page, or by one offset window.
            step = 1 if page_field == "page" else limit
            if previous is not None and current != previous + step:
                raise InvalidOptions("Collected pages must be consecutive publisher pages.")
            previous = current
        marker = recipe.query_hash()
        if marker in hashes:
            raise InvalidOptions("The same page appears twice in the collected list.")
        hashes.add(marker)
    return reports


def _has_pages(recipe: WorkflowRequest) -> bool:
    if isinstance(recipe, Prospect):
        return recipe.inputs.mode in ("new_licenses", "moves")
    return recipe.workflow in _PAGE_FIELD


def _continuation(reports: list[WorkflowReport]) -> tuple[WorkflowRequest | None, str | None]:
    """The next typed request, and why the collection stops when it does."""
    last = reports[-1]
    recipe = last.recipe
    if not _has_pages(recipe):
        return None, None
    if any(source.error or source.incomplete for source in last.sources):
        return None, (
            "The last collected page keeps a failed or incomplete source read, so the next "
            "page is not confirmed; re-run that page to repair the collection."
        )
    if (
        isinstance(recipe, (Erate, Prospect))
        and last.coverage.total is not None
        and recipe.inputs.page * recipe.limit >= last.coverage.total
    ):
        # Socrata suggests another offset on any full page, including an exact final page.
        return None, None
    source = _paging_source(last)
    if source is None:
        return None, (
            "The last collected page has no source that defines the page, so the next page "
            "is not confirmed."
        )
    following = source.next_call
    if following is None:
        return None, None  # The publisher ended the result set.
    request = _advanced(recipe, source)
    if request is None:
        return None, _refused(recipe, source)
    if request.query_hash() in {page.recipe.query_hash() for page in reports}:
        return None, "The publisher's own continuation repeats an already collected page."
    return request, None


def _paging_source(report: WorkflowReport) -> SourceResult | None:
    """The one source whose result defines a page of this workflow."""
    recipe = report.recipe
    if isinstance(recipe, (Erate, Prospect)):
        call = (
            prospect.plan(recipe)[0][0]
            if isinstance(recipe, Prospect)
            else erate.applications_call(recipe.inputs, recipe.limit)
        )
        return next((source for source in report.sources if _same_call(source.call, call)), None)
    if (target := _PAGED.get(recipe.workflow)) is not None:
        return next(
            (
                source
                for source in report.sources
                if (source.call.provider, source.call.capability) == target
            ),
            None,
        )
    return None


def _same_call(stored: RecordCall, expected: RecordCall) -> bool:
    """Identity of the request itself; a cache directive is not part of the query."""
    return (
        stored.provider == expected.provider
        and stored.capability == expected.capability
        and stored.options == expected.options
    )


def _advanced(recipe: WorkflowRequest, source: SourceResult) -> WorkflowRequest | None:
    """The typed request one page on, only where the publisher confirmed the step."""
    following = source.next_call
    if following is None:
        return None
    step = _step(source.call, following)
    if step is None:
        return None
    if isinstance(recipe, (Erate, Prospect)):
        limit = source.call.options.get("limit")
        page = recipe.inputs.page
        if (
            step.field != "offset"
            or not isinstance(limit, int)
            or limit != recipe.limit
            or step.current != (page - 1) * limit
            or step.confirmed != page * limit
        ):
            return None
        inputs: _Inputs = recipe.inputs.model_copy(update={"page": page + 1})
    elif isinstance(recipe, Market):
        limit = source.call.options.get("limit")
        page = recipe.inputs.page
        if step.field != "page" or step.current != page or step.confirmed != page + 1:
            return None
        if not isinstance(limit, int) or limit != recipe.limit:
            return None
        if (page + 1) * limit > RESULT_WINDOW:
            return None
        inputs = recipe.inputs.model_copy(update={"page": page + 1})
    elif isinstance(recipe, Spending):
        page = recipe.inputs.page
        if step.field != "page" or step.current != page or step.confirmed != page + 1:
            return None
        inputs = recipe.inputs.model_copy(update={"page": page + 1})
    elif isinstance(recipe, Licenses):
        limit = source.call.options.get("limit")
        offset = recipe.inputs.offset
        if (
            step.field != "offset"
            or not isinstance(limit, int)
            or limit != recipe.limit
            or step.current != offset
            or step.confirmed != offset + limit
        ):
            return None
        inputs = recipe.inputs.model_copy(update={"offset": step.confirmed})
    else:
        return None
    request = recipe.model_copy(update={"inputs": inputs, "previous": None, "preview": False})
    try:
        return parse_workflow_request(request.model_dump(mode="json"))
    except ValidationError:
        return None  # The publisher offers a page this workflow's schema cannot name.


def _step(call: RecordCall, following: RecordCall) -> _Step | None:
    """The numbered page or offset the publisher's own continuation advances."""
    if (call.provider, call.capability) != (following.provider, following.capability):
        return None
    changed = {
        key
        for key in call.options.keys() | following.options.keys()
        if call.options.get(key) != following.options.get(key)
    }
    if changed not in ({"page"}, {"offset"}):
        return None
    field = next(iter(changed))
    current = call.options.get(field)
    confirmed = following.options.get(field)
    if isinstance(current, bool) or not isinstance(current, int):
        return None
    if isinstance(confirmed, bool) or not isinstance(confirmed, int):
        return None
    if confirmed <= current:  # A cursor that repeats or moves back is not a next page.
        return None
    return _Step(field, current, confirmed)


def _refused(recipe: WorkflowRequest, source: SourceResult) -> str:
    """Why a cursor the publisher returned cannot be followed, for honest guidance."""
    following = source.next_call
    if following is None or _step(source.call, following) is None:
        return (
            "The publisher's own continuation does not advance by one numbered page or "
            "offset window, so the next page is not confirmed."
        )
    if isinstance(recipe, (Erate, Prospect)):
        bound = "inputs.page at or below 10000"
    elif isinstance(recipe, Market):
        bound = f"inputs.page times limit within the publisher's {RESULT_WINDOW}-result window"
    elif isinstance(recipe, Spending):
        bound = "inputs.page at or below 1000"
    else:
        bound = "inputs.offset at or below 10000"
    return f"The publisher offers another page past this workflow's schema bound ({bound})."


def _merged_rows(pages: list[WorkflowReport], problems: list[str]) -> tuple[list[Row], list[str]]:
    """Merge page rows by stable key, remapping every citation to the merged sources."""
    rows: list[Row] = []
    index: dict[str, Row] = {}
    shift = 0
    for position, page in enumerate(pages, start=1):
        for row in page.rows:
            moved = _shift_row(row, shift)
            kept = index.get(moved.key)
            if kept is None:
                index[moved.key] = moved
                rows.append(moved)
            elif _content(kept) == _content(moved):
                problems.append(
                    f"Page {position} returned row {moved.key} again; it is listed once."
                )
            else:
                _absorb(kept, moved)
                problems.append(
                    f"Page {position} returned a different row under {moved.key}; the first row "
                    "stays and the disagreement is listed in its conflicts."
                )
        shift += len(page.sources)
    _orphan_problems(rows, index, problems)
    return rows, problems


def _shift_row(row: Row, shift: int) -> Row:
    moved = row.model_copy(deep=True)
    if shift:
        for cell in moved.fields.values():
            cell.source += shift
        for cells in moved.conflicts.values():
            for cell in cells:
                cell.source += shift
    return moved


def _cell(cell: Fact) -> _Cell:
    """A page-independent cell fingerprint: the source index is positional only."""
    return (cell.value, cell.record_id, cell.path, cell.confidence)


def _content(row: Row) -> _Content:
    """A page-independent fingerprint: identical content from two pages is one row."""
    return (
        {name: _cell(cell) for name, cell in row.fields.items()},
        row.gaps,
        {name: link.model_dump_json() for name, link in row.links.items()},
        {name: [_cell(cell) for cell in cells] for name, cells in row.conflicts.items()},
    )


def _absorb(kept: Row, later: Row) -> None:
    """Keep the first row of a key and surface the later disagreement on it."""
    for name, cell in later.fields.items():
        current = kept.fields.get(name)
        if current is None:
            kept.fields[name] = cell
        elif _cell(current) != _cell(cell):
            listed = kept.conflicts.get(name)
            if listed is None:
                kept.conflicts[name] = [current, cell]
            else:
                listed.append(cell)
    for name, cells in later.conflicts.items():
        existing = kept.conflicts.setdefault(name, [])
        for cited in cells:
            if cited not in existing:
                existing.append(cited)
    for name, link in later.links.items():
        kept.links.setdefault(name, link)
    for name, gap in later.gaps.items():
        kept.gaps.setdefault(name, gap)


def _orphan_problems(rows: list[Row], index: dict[str, Row], problems: list[str]) -> None:
    """A linked child whose application row is missing stays, with the problem named."""
    for row in rows:
        if "application" not in row.links:
            continue
        cell = row.fields.get("application.application_number")
        if cell is None or not isinstance(cell.value, str):
            continue
        if f"form470:{cell.value}" in index:
            continue
        row.gaps["application"] = (
            f"The Form 470 application row for {cell.value}, cited by this link, is not among "
            "the collected rows."
        )
        problems.append(f"Row {row.key} cites an application row that is not in the collection.")


def _merged_coverage(
    pages: list[WorkflowReport],
    rows: list[Row],
    following: WorkflowRequest | None,
    stop: str | None,
    failures: list[tuple[int, SourceResult]],
    problems: list[str],
) -> _Collected:
    """Merge coverage, preserving every note and reporting drift and shortfalls."""
    coverage = pages[0].coverage.model_copy(deep=True)
    if len(pages) > 1:
        coverage.scope = coverage.scope.replace("One page of ", f"{len(pages)} pages of ", 1)
    limitations: list[str] = []
    for page in pages:
        for note in page.coverage.limitations:
            if page is not pages[-1] and note.startswith("Continue with inputs."):
                continue
            if note not in limitations:
                limitations.append(note)
    notes: list[str] = []
    for position, _source in failures:
        notes.append(
            f"Page {position} kept a failed or incomplete source read; its rows carry the "
            "gaps and its sources carry the error."
        )
    budgets = 0
    for position, page in enumerate(pages, start=1):
        if any(_BUDGET_NOTE in note for note in page.coverage.limitations):
            budgets += 1
            notes.append(f"Page {position} reached its call budget before every step ran.")
    drift = False
    totals = [page.coverage.total for page in pages if page.coverage.total is not None]
    if totals:
        coverage.total = totals[-1]
        if len(set(totals)) > 1:
            drift = True
            notes.append(
                "The publisher's reported total moved between collected pages: "
                + " then ".join(str(total) for total in totals)
                + "."
            )
    if isinstance(pages[0].recipe, Erate) and coverage.total is not None and following is None:
        delivered = sum(1 for row in rows if row.key.startswith("form470:"))
        if delivered != coverage.total:
            drift = True
            notes.append(
                f"The count reported {coverage.total} matching applications and the collected "
                f"pages deliver {delivered} distinct ones."
            )
    first = pages[0].recipe
    if (
        isinstance(first, Prospect)
        and _has_pages(first)
        and first.inputs.page == 1
        and coverage.total is not None
        and following is None
        and len(rows) != coverage.total
    ):
        drift = True
        notes.append(
            f"The city counted {coverage.total} license events. Collected {len(rows)}."
        )
    for note in [*problems, *notes]:
        if note not in limitations:
            limitations.append(note)
    coverage.limitations = limitations
    coverage.exhaustive = (
        all(page.coverage.exhaustive for page in pages)
        and following is None
        and stop is None
        and not failures
        and not drift
    )
    names: list[str] = []
    for page in pages:
        for name in page.coverage.investigations:
            if name not in names:
                names.append(name)
    merged: dict[str, Investigation] = {}
    for name in names:
        parts = [
            page.coverage.investigations[name]
            for page in pages
            if name in page.coverage.investigations
        ]
        merged[name] = _merged_investigation(parts)
    coverage.investigations = merged
    return _Collected(coverage=coverage, budgets=budgets, drift=drift)


def _merged_investigation(parts: list[Investigation]) -> Investigation:
    """Sum one investigation across pages; every part covered the same universe."""
    universe = parts[0].universe
    if len(parts) > 1:
        merged = universe.replace("this page", "all collected pages")
        universe = merged if merged != universe else f"{universe} across collected pages"
    unchecked: list[str] = []
    for part in parts:
        unchecked.extend(part.unchecked_keys or [])
    return Investigation(
        universe=universe,
        considered=sum(part.considered for part in parts),
        checked=sum(part.checked for part in parts),
        verified=sum(part.verified for part in parts),
        unchecked_keys=unchecked or None,
    )


def _pending(
    pages: list[WorkflowReport],
    following: WorkflowRequest | None,
    stop: str | None,
) -> bool:
    """Whether more publisher rows are readable: confirmed, refused, or cursor-held."""
    if following is not None or stop is not None:
        return True
    if not _has_pages(pages[0].recipe):
        # Other workflows stay single results, but say partial when a source
        # itself offers more than it returned.
        return any(source.next_call for page in pages for source in page.sources)
    return False


def _merged_status(
    pages: list[WorkflowReport],
    rows: list[Row],
    following: WorkflowRequest | None,
    stop: str | None,
    failures: list[tuple[int, SourceResult]],
    problems: list[str],
) -> _Status:
    if not rows:
        return "failed" if failures else "empty"
    pending = _pending(pages, following, stop)
    if pending or failures or problems or any(page.status == "partial" for page in pages):
        return "partial"
    return "complete"


def _continuation_text(request: WorkflowRequest) -> str:
    """How to read the next page, in the workflow's own inputs."""
    inputs = request.inputs
    if isinstance(inputs, (ErateInputs, MarketInputs, SpendingInputs, ProspectInputs)):
        return f"Continue with inputs.page={inputs.page} and limit={request.limit}."
    if isinstance(inputs, LicenseInputs):
        return f"Continue with inputs.offset={inputs.offset} and limit={request.limit}."
    return f"Continue this {request.workflow} workflow with its next numbered page."


def _guidance(
    pages: list[WorkflowReport],
    rows: list[Row],
    sources: list[SourceResult],
    status: _Status,
    following: WorkflowRequest | None,
    stop: str | None,
    failures: list[tuple[int, SourceResult]],
    collected: _Collected,
    problems: list[str],
) -> str:
    workflow = pages[0].recipe.workflow
    windows = (
        f"{len(pages)} consecutive {workflow} pages" if len(pages) > 1 else f"one {workflow} page"
    )
    count = f"{len(rows)} evidence rows" if len(rows) != 1 else "one evidence row"
    reads = f"{len(sources)} source reads" if len(sources) != 1 else "one source read"
    sentences = [f"Collected {windows} with {count} from {reads}."]
    if following is not None:
        sentences.append(_continuation_text(following))
    elif stop is not None:
        sentences.append(stop)
    elif _pending(pages, following, stop) and following is None and stop is None:
        # A workflow without numbered pages keeps its own continuation contract.
        sentences.append(
            "More records may be available. Use the continuation in sources[].next_call."
        )
    if failures:
        sentences.append(
            f"{len(failures)} source reads failed or finished incomplete; their errors and "
            "row gaps are preserved, and the affected page can be re-run."
        )
    if collected.budgets:
        sentences.append(
            f"{collected.budgets} of {len(pages)} pages reached their call budget before "
            "every step ran."
        )
    if collected.drift:
        sentences.append("Review the coverage notes for total drift and incomplete coverage.")
    if problems:
        sentences.append("Repeated or contradictory rows are flagged in the coverage notes.")
    if not rows:
        sentences.append(
            "No supported records returned. Review source errors and any retry delays."
            if status == "failed"
            else "No matching records in the checked scope. This cannot establish absence."
        )
    elif status == "partial":
        sentences.append("Use the cited fields only. Review missing evidence and conflicts.")
    else:
        sentences.append("Cite the selected records with their source URLs and retrieval times.")
    return " ".join(sentences)
