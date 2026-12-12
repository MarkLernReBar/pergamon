"""Optional broader federal screening with the caller's explicit call budget.

The shared-token sweep is unchanged. This file covers what happens after it:
one distinctive company-name recipient text per uncovered incorporated name,
person-only names skipped, duplicate names sharing one search and one award
read, and unsuccessful searches earning no coverage credit.
"""

from __future__ import annotations

from datetime import UTC, datetime
from typing import NamedTuple

from pergamon.contracts import ErrorDetail, SourceProvenance
from pergamon.federal import AWARD_TYPES, LOCATION, NO_NAME, PAGE, START, _name_query, federal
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
    name_fact = license.fact("facts.legal_name")
    row = Row(key=f"chicago:account:{account}", fields={"legal_name": name_fact})
    return Op(license, row)


def _search_row(award_id: str, name: str, location: str) -> Record:
    return Record(
        id=f"search-{award_id}",
        kind="award",
        title=name,
        identifiers={"generated_internal_id": award_id},
        facts={"recipient_name": name, "recipient_location": location},
    )


def _award_row(
    award_id: str, piid: str, uei: str, name: str, location: str
) -> Record:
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
    """Minimal USAspending service: search pages by recipient text, one detail by id."""

    def __init__(self, searches: dict[str, object], awards: dict[str, Record | None]):
        self.searches = searches
        self.awards = awards
        self.calls: list[RecordCall] = []

    async def read(
        self, request: RecordsRequest, request_id: str, *, columns: tuple[str, ...] = ()
    ) -> Evidence:
        sources = []
        for call in request.calls:
            self.calls.append(call)
            if call.capability == "awards.search":
                text = str(call.options["recipient_search_text"][0])
                value = self.searches.get(text, [])
                if value == "error":
                    sources.append(
                        SourceResult(
                            call=call,
                            status="error",
                            error=ErrorDetail(
                                code="upstream_error",
                                message="USAspending returned 503",
                                retryable=True,
                                upstream_status=503,
                            ),
                        )
                    )
                else:
                    sources.append(_source(call, list(value)))  # type: ignore[arg-type]
            else:
                award = self.awards.get(str(call.options["award_id"]))
                sources.append(_source(call, [award] if award is not None else []))
        return Evidence(
            status="complete",
            sources=sources,
            record_count=sum(len(source.records) for source in sources),
            shared_dois={},
        )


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


def _texts(fake: Fake) -> list[str]:
    return [
        str(call.options["recipient_search_text"][0])
        for call in fake.calls
        if call.capability == "awards.search"
    ]


def test_name_query_requires_a_company_or_industry_word():
    assert _name_query("EVERBLUE HEATING INC") == "EVERBLUE HEATING"
    assert _name_query("ZEPHYR MECHANICAL LLC") == "ZEPHYR MECHANICAL"
    assert _name_query("JOHN SMITH PLUMBING") == "JOHN SMITH PLUMBING"
    # A legal form alone does not turn a personal name into a company name.
    assert _name_query("JOHN SMITH INC") is None
    # A name made only of measured over-full words cannot carry a narrow search.
    assert _name_query("AIR SERVICE LLC") is None


async def test_one_distinctive_search_per_uncovered_firm_after_shared_sweep():
    ops = [
        _op("1", "EVERBLUE HEATING LLC", "100 W TEST ST"),
        _op("2", "NORTHSIDE HEATING INC", "200 W TEST ST"),
        _op("3", "CORE MECHANICAL LLC", "300 W TEST ST"),
    ]
    fake = Fake({"HEATING": [], "CORE MECHANICAL": []}, {})
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {"1", "2", "3"}
    assert _texts(fake) == ["HEATING", "CORE MECHANICAL"]

    step = run.report.coverage.investigations["federal_awards"]
    assert (step.considered, step.checked, step.verified) == (3, 3, 0)
    assert all(
        op.row.gaps["federal_award"].startswith("No federal prime award corroborated")
        for op in ops
    )
    assert any("2 recipient searches" in text for text in run.report.coverage.limitations)

    # The distinctive call preserves the same bounded scope as the shared sweep.
    scope = fake.calls[-1].options
    assert scope["locations"] == [LOCATION]
    assert scope["award_type_codes"] == list(AWARD_TYPES)
    assert scope["start_date"] == START
    assert scope["limit"] == PAGE


async def test_duplicate_names_share_one_search_and_one_award_read(monkeypatch):
    # No usable shared token, so every uncovered name is screened on its own text.
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    ops = [
        _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST"),
        _op("2", "ZEPHYR MECHANICAL INC", "100 W TEST ST"),
        _op("3", "QUARTZ COOLING LLC", "300 W TEST ST", "60630"),
    ]
    award = _award_row(
        "A-1",
        "GS07P-11-C-0001",
        "YSN7VWAC89M1",
        "ZEPHYR MECHANICAL LLC",
        "100 W TEST ST, CHICAGO, IL 60612",
    )
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                _search_row("A-1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST, CHICAGO, IL 60612")
            ],
            "QUARTZ COOLING": [],
        },
        {"A-1": award},
    )
    run = _run(fake, max_calls=10)

    screened = await federal(run, ops)
    assert screened == {"1", "2", "3"}
    assert _texts(fake) == ["ZEPHYR MECHANICAL", "QUARTZ COOLING"]
    # Two operators need the same recipient record, but only one detail lookup runs.
    assert [call.capability for call in fake.calls].count("awards.get") == 1
    assert ops[0].row.fields["federal_award"].value == "GS07P-11-C-0001"
    assert "legal forms" in ops[1].row.gaps["federal_award"]

    step = run.report.coverage.investigations["federal_awards"]
    assert (step.checked, step.verified) == (3, 1)


async def test_person_only_name_is_skipped_with_a_reason():
    ops = [
        _op("9", "JOHN SMITH", "900 W TEST ST"),
        _op("10", "QUARTZ COOLING LLC", "1000 W TEST ST"),
    ]
    fake = Fake({"QUARTZ COOLING": []}, {})
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {"10"}
    assert _texts(fake) == ["QUARTZ COOLING"]
    assert ops[0].row.gaps["federal_award"] == NO_NAME
    assert run.report.coverage.investigations["federal_awards"].checked == 1


async def test_failed_search_is_not_credited_and_does_not_retry():
    ops = [
        _op("1", "QUARTZ COOLING LLC", "100 W TEST ST"),
        _op("2", "VECTOR PLUMBING LLC", "200 W TEST ST"),
    ]
    fake = Fake({"QUARTZ COOLING": "error", "VECTOR PLUMBING": []}, {})
    run = _run(fake, max_calls=1)

    assert await federal(run, ops) == set()
    assert len(fake.calls) == 1
    assert run.report.coverage.investigations["federal_awards"].checked == 0
    assert [source.status for source in run.report.sources] == ["error"]
    assert all(
        op.row.gaps["federal_award"] == "This name was not covered by a successful federal search."
        for op in ops
    )
    assert any(
        "Call budget reached before every federal search ran." in text
        for text in run.report.coverage.limitations
    )


async def test_failed_award_read_is_shared_not_repeated(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    ops = [
        _op("1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST"),
        _op("2", "ZEPHYR MECHANICAL INC", "200 W TEST ST"),
    ]
    fake = Fake(
        {
            "ZEPHYR MECHANICAL": [
                _search_row("A-1", "ZEPHYR MECHANICAL LLC", "100 W TEST ST, CHICAGO, IL 60612")
            ]
        },
        {},
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {"1", "2"}
    # One recipient phrase and one failed award read, not one per operator.
    assert _texts(fake) == ["ZEPHYR MECHANICAL"]
    assert [call.capability for call in fake.calls].count("awards.get") == 1
    assert all("federal_award" not in op.row.fields for op in ops)
    assert run.report.coverage.investigations["federal_awards"].verified == 0
    assert any("1 award detail lookups" in text for text in run.report.coverage.limitations)


async def test_a_larger_explicit_budget_screens_every_named_firm():
    names = [
        ("1", "ALPHA HEATING LLC"),
        ("2", "BRAVO COOLING LLC"),
        ("3", "CHARLIE PLUMBING LLC"),
        ("4", "DELTA MECHANICAL LLC"),
        ("5", "ECHO ENERGY LLC"),
    ]
    ops = [_op(account, name, f"{account}00 W TEST ST") for account, name in names]
    fake = Fake({}, {})
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {account for account, _ in names}
    assert len(_texts(fake)) == 5
    assert run.report.coverage.investigations["federal_awards"].checked == 5
    assert any("5 recipient searches" in text for text in run.report.coverage.limitations)


async def test_recent_corroborated_example_is_preferred_and_unchecked_rows_are_named():
    name = "ZEPHYR MECHANICAL LLC"
    street = "100 W TEST ST"
    location = street + ", CHICAGO, IL 60612"
    company = _op("1", name, street)
    uncovered = _op("2", "PERSON NAME", "200 W TEST ST")
    old = _search_row("A-1", name, location)
    old.facts["start_date"] = "2011-03-01"
    recent = _search_row("A-2", name, location)
    recent.facts["start_date"] = "2022-05-01"
    details = _award_row("A-2", "P2", "YSN7VWAC89M1", name, location)
    details.facts.update({
        "amount": 0,
        "currency": "USD",
        "awarding_agency": "City Research",
        "start_date": "2022-05-01",
        "end_date": "2022-07-01",
    })
    details.url = "https://www.usaspending.gov/award/A-2"
    fake = Fake({"ZEPHYR MECHANICAL": [old, recent]}, {"A-2": details})
    run = _run(fake, max_calls=2)
    assert await federal(run, [company, uncovered]) == {"1"}
    assert fake.calls[1].options == {"award_id": "A-2"}
    assert company.row.fields["federal_award_amount"].value == 0
    assert company.row.fields["federal_award_currency"].value == "USD"
    assert company.row.fields["federal_award_url"].value == details.url
    assert company.row.fields["federal_award"].value == "P2"
    step = run.report.coverage.investigations["federal_awards"]
    assert step.unchecked_keys == [uncovered.row.key]
