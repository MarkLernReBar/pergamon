"""Ordered follow-through on server-returned federal recipient pages.

A shared MECHANICAL recipient page held the only corroborating award, and the
cursor the server returned for page two was discarded with budget still unspent.
These tests fix the behaviour: a cursor the server returned is read in order,
after every search has had its first page, only while the caller's budget lasts,
once per cursor, and never when no cursor exists. A search that stops early is
reported as a shortfall, not as a complete screen.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

import pytest

from pergamon.contracts import ErrorDetail, SourceProvenance
from pergamon.federal import (
    AWARD_TYPES,
    BUDGET,
    FAILED,
    LOCATION,
    NO_NAME,
    PAGE,
    START,
    Query,
    federal,
)
from pergamon.questions import AskRequest, Coverage, Report, Row
from pergamon.research import Evidence, Record, RecordCall, RecordsRequest, SourceResult
from pergamon.run import Pick, Run


class Op(NamedTuple):
    license: Pick
    row: Row


def _op(account: str, name: str, street: str, zip_code: str = "60612") -> Op:
    record = Record(
        id=f"license-{account}",
        kind="organization",
        title=name,
        identifiers={"license_id": f"{account}-1"},
        facts={
            "account_number": account,
            "legal_name": name,
            "address": street,
            "city": "CHICAGO",
            "state": "IL",
            "zip_code": zip_code,
        },
    )
    license = Pick(0, record)
    row = Row(
        key=f"chicago:account:{account}", fields={"legal_name": license.fact("facts.legal_name")}
    )
    return Op(license, row)


def _search_row(award_id: str, name: str, location: str) -> Record:
    return Record(
        id=f"search-{award_id}",
        kind="award",
        title=name,
        identifiers={"generated_internal_id": award_id},
        facts={"recipient_name": name, "recipient_location": location},
    )


def _award_row(award_id: str, piid: str, uei: str, name: str, location: str) -> Record:
    return Record(
        id=award_id,
        kind="award",
        title="Federal award",
        identifiers={
            "generated_internal_id": award_id,
            "award_id": piid,
            "recipient_uei": uei,
        },
        facts={
            "recipient_name": name,
            "recipient_location": location,
            "start_date": "2011-03-01",
            "end_date": "2011-09-30",
        },
    )


def _source(call: RecordCall, records: list[Record]) -> SourceResult:
    provenance = (
        SourceProvenance(
            source_urls=["https://api.usaspending.gov/api/v2/search/spending_by_award/"],
            fetched_at=datetime.now(UTC),
            upstream_status=200,
        )
        if records
        else None
    )
    return SourceResult(
        call=call,
        status="ok" if records else "empty",
        provenance=provenance,
        records=records,
    )


class Fake:
    """USAspending stub: one page list per recipient text, one detail per award id.

    A page is served only when the server returned its cursor: asking for a page
    beyond the served range is a test failure, not an empty result.
    """

    def __init__(
        self,
        searches: dict[str, list[object]],
        awards: dict[str, Record | None],
        *,
        repeat: set[int] | None = None,
    ):
        self.searches = searches
        self.awards = awards
        self.repeat = repeat or set()
        self.calls: list[RecordCall] = []

    async def read(
        self, request: RecordsRequest, request_id: str, *, columns: tuple[str, ...] = ()
    ) -> Evidence:
        sources = []
        for entry in request.calls:
            self.calls.append(entry)
            if entry.capability == "awards.search":
                sources.append(self._search(entry))
            else:
                award = self.awards.get(str(entry.options["award_id"]))
                sources.append(_source(entry, [award] if award is not None else []))
        return Evidence(
            status="complete",
            sources=sources,
            record_count=sum(len(source.records) for source in sources),
            shared_dois={},
        )

    def _search(self, entry: RecordCall) -> SourceResult:
        text = str(entry.options["recipient_search_text"][0])
        page = int(entry.options.get("page", 1))
        pages = self.searches[text]
        assert 1 <= page <= len(pages), f"page {page} was requested with no such cursor"
        served = pages[page - 1]
        if served == "error":
            return SourceResult(
                call=entry,
                status="error",
                error=ErrorDetail(
                    code="upstream_error",
                    message="USAspending returned 503",
                    retryable=True,
                    upstream_status=503,
                ),
            )
        source = _source(entry, list(served))  # type: ignore[arg-type]
        if page in self.repeat:
            return source.model_copy(update={"next_call": entry})
        if page < len(pages):
            return source.model_copy(
                update={
                    "next_call": entry.model_copy(
                        update={"options": {**entry.options, "page": page + 1}}
                    )
                }
            )
        return source


def _run(fake: Fake, max_calls: int) -> Run:
    request = AskRequest(question="federal screening", max_calls=max_calls)
    report = Report(
        status="empty",
        question=request.question,
        guidance="",
        recipe=request,
        coverage=Coverage(scope="test"),
    )
    return Run(fake, request, report, "req")


def _pages(fake: Fake) -> list[int | None]:
    return [
        int(call.options["page"]) if "page" in call.options else None
        for call in fake.calls
        if call.capability == "awards.search"
    ]


def _limitations(run: Run) -> str:
    return "\n".join(run.report.coverage.limitations)


# --- a real hit on a later page ----------------------------------------------


async def test_the_corroborating_award_on_the_second_page_is_linked(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    name = "ZEPHYR MECHANICAL LLC"
    street = "100 W TEST ST"
    location = street + ", CHICAGO, IL 60612"
    op = _op("1", name, street)
    award = _award_row("A-2", "GS07P-11-C-0002", "ABCDEFGH1234", name, location)
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                # Page one carries only a legal-form contradiction, so no detail runs.
                [_search_row("A-1", "ZEPHYR MECHANICAL INC", location)],
                [_search_row("A-2", name, location)],
            ]
        },
        {"A-2": award},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    assert _pages(fake) == [None, 2]
    assert [call.capability for call in fake.calls] == [
        "awards.search",
        "awards.search",
        "awards.get",
    ]
    assert op.row.fields["federal_award"].value == "GS07P-11-C-0002"
    assert op.row.fields["federal_award"].confidence == "corroborated"
    assert "federal_award" not in op.row.gaps
    assert run.report.coverage.investigations["federal_awards"].verified == 1

    # The continuation preserves the bounded scope of the first page and asks only
    # for the page the server named.
    first, second = fake.calls[:2]
    for key in ("recipient_search_text", "locations", "award_type_codes", "start_date", "limit"):
        assert second.options[key] == first.options[key]
    assert second.options["page"] == 2
    assert second.options["locations"] == [LOCATION]
    assert second.options["award_type_codes"] == list(AWARD_TYPES)
    assert second.options["start_date"] == START
    assert second.options["limit"] == PAGE
    assert any("over 2 recipient pages" in text for text in run.report.coverage.limitations)


async def test_a_later_page_with_a_conflicting_suffix_spends_no_detail_slot(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "CORE MECHANICAL, LLC", "300 W TEST ST")
    location = "300 W TEST ST, CHICAGO, IL 60612"
    fake = Fake(
        {
            "CORE MECHANICAL": [
                [_search_row("A-1", "CORE MECHANICAL INC", location)],
                [
                    _search_row("A-2", "CORE MECHANICAL INC", location),
                    _search_row("A-3", "CORE MECHANICAL CORPORATION", location),
                ],
            ]
        },
        {
            "A-2": _award_row(
                "A-2", "GS07P-12-C-0002", "ABCDEFGH1234", "CORE MECHANICAL INC", location
            ),
        },
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    # Page two was read, and every name-only contradiction was rejected there too.
    assert _pages(fake) == [None, 2]
    assert [call.capability for call in fake.calls] == ["awards.search", "awards.search"]
    assert "federal_award" not in op.row.fields
    assert "legal forms" in op.row.gaps["federal_award"]
    assert run.report.coverage.investigations["federal_awards"].verified == 0


# --- budget, ordering and repeats --------------------------------------------


async def test_a_returned_page_is_not_read_without_budget_and_says_so(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST")
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                [_search_row("A-1", "ZEPHYR MECHANICAL INC", "100 W TEST ST, CHICAGO, IL 60612")],
                [_search_row("A-2", "OTHER MECHANICAL LLC", "1 W TEST ST, CHICAGO, IL 60612")],
            ]
        },
        {},
    )
    run = _run(fake, max_calls=1)

    assert await federal(run, [op]) == {"1"}
    # One call, and it is the first page: the second page was never requested.
    assert _pages(fake) == [None]
    assert run.incomplete
    assert any(
        "before every federal recipient page was followed" in text
        for text in run.report.coverage.limitations
    )
    # The page-one verdict keeps its reason, and the unread page is named after it:
    # a rejection on page one is not a complete screen either.
    gap = op.row.gaps["federal_award"]
    assert gap.startswith("Federal recipient rejected.")
    assert gap.endswith(BUDGET)
    assert run.report.coverage.investigations["federal_awards"].checked == 1


async def test_every_first_page_runs_before_any_search_takes_a_second(monkeypatch):
    alpha, bravo = (
        _op("1", "ALPHA HEATING LLC", "100 W TEST ST"),
        _op("2", "BRAVO COOLING LLC", "200 W TEST ST"),
    )
    queries = [Query("ALPHA", [0]), Query("BRAVO", [1])]
    monkeypatch.setattr("pergamon.federal._queries", lambda names: queries)
    fake = Fake(
        {
            "ALPHA": [
                [_search_row("A-1", "SOMEONE ELSE LLC", "1 W TEST ST, CHICAGO, IL 60612")],
                [_search_row("A-2", "SOMEONE ELSE LLC", "1 W TEST ST, CHICAGO, IL 60612")],
            ],
            "BRAVO": [
                [_search_row("B-1", "SOMEONE ELSE LLC", "2 W TEST ST, CHICAGO, IL 60612")],
                [_search_row("B-2", "SOMEONE ELSE LLC", "2 W TEST ST, CHICAGO, IL 60612")],
            ],
        },
        {},
    )
    run = _run(fake, max_calls=2)

    assert await federal(run, [alpha, bravo]) == {"1", "2"}
    # With exactly two calls, both firms are screened on their own first page and
    # neither returned page is read: a long page one cannot starve another query.
    assert [
        (call.options["recipient_search_text"], call.options.get("page")) for call in fake.calls
    ] == [
        (["ALPHA"], None),
        (["BRAVO"], None),
    ]
    assert alpha.row.gaps["federal_award"].endswith(BUDGET)
    assert bravo.row.gaps["federal_award"].endswith(BUDGET)
    assert any(
        "before every federal recipient page was followed" in text
        for text in run.report.coverage.limitations
    )


async def test_a_repeated_cursor_stops_the_search_instead_of_looping(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST")
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                [_search_row("A-1", "ZEPHYR MECHANICAL INC", "100 W TEST ST, CHICAGO, IL 60612")],
                [_search_row("A-2", "ZEPHYR MECHANICAL INC", "100 W TEST ST, CHICAGO, IL 60612")],
                [_search_row("A-3", "ZEPHYR MECHANICAL INC", "100 W TEST ST, CHICAGO, IL 60612")],
            ]
        },
        {},
        repeat={2},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    # Page two handed back its own cursor, so page three was never requested.
    assert _pages(fake) == [None, 2]
    assert run.incomplete
    assert any("cursor was repeated" in text for text in run.report.coverage.limitations)
    assert op.row.gaps["federal_award"].endswith("so the search stopped there.")


async def test_a_repeated_award_across_pages_is_read_once(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    name = "ZEPHYR MECHANICAL LLC"
    location = "100 W TEST ST, CHICAGO, IL 60612"
    op = _op("1", name, "100 W TEST ST")
    shared = _search_row("A-1", name, location)
    fake = Fake(
        {"ZEPHYR MECHANICAL": [[shared], [shared]]},
        {"A-1": _award_row("A-1", "GS07P-11-C-0001", "YSN7VWAC89M1", name, location)},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    assert _pages(fake) == [None, 2]
    # The same award on both pages costs one detail lookup, not two.
    assert [call.capability for call in fake.calls].count("awards.get") == 1
    assert op.row.fields["federal_award"].value == "GS07P-11-C-0001"


# --- honest shortfalls --------------------------------------------------------


async def test_a_failed_later_page_is_not_a_complete_screen(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST")
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                [_search_row("A-1", "ZEPHYR MECHANICAL INC", "100 W TEST ST, CHICAGO, IL 60612")],
                "error",
            ]
        },
        {},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    assert _pages(fake) == [None, 2]
    assert run.incomplete
    assert any("recipient page failed" in text for text in run.report.coverage.limitations)
    assert op.row.gaps["federal_award"].endswith(FAILED)
    assert "federal_award" not in op.row.fields
    # Page one did cover the name, so the credit is real; the shortfall is named.
    assert run.report.coverage.investigations["federal_awards"].checked == 1
    assert [source.status for source in run.report.sources] == ["ok", "error"]


async def test_scope_names_the_rows_read_and_the_names_left_unsearched(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    covered = _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST")
    person = _op("2", "AIR SERVICE LLC", "200 W TEST ST")
    fake = Fake(
        {"ZEPHYR MECHANICAL": [[], []]},
        {},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [covered, person]) == {"1"}
    assert _pages(fake) == [None, 2]
    step = run.report.coverage.investigations["federal_awards"]
    assert (step.considered, step.checked, step.verified) == (2, 1, 0)
    assert step.unchecked_keys == [person.row.key]
    assert person.row.gaps["federal_award"] == NO_NAME
    assert covered.row.gaps["federal_award"].startswith("No federal prime award corroborated")
    limitations = _limitations(run)
    assert "1 recipient searches over 2 recipient pages" in limitations
    assert "not complete federal coverage" in limitations


@pytest.mark.parametrize("max_calls", [1, 2, 3])
async def test_a_page_is_never_requested_beyond_the_served_cursor(monkeypatch, max_calls):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST")
    fake = Fake(
        {"ZEPHYR MECHANICAL": [[], []]},
        {},
    )
    run = _run(fake, max_calls=max_calls)

    assert await federal(run, [op]) == {"1"}
    # Two pages are served, so at most one continuation is ever requested and the
    # fake fails the test on any page it did not hand out.
    assert _pages(fake) in ([None], [None, 2])
    assert len(fake.calls) <= max_calls
