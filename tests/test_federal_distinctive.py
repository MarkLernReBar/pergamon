"""Distinctive registered-firm recipient searches, and who is never searched.

The shared-token sweep and the per-name distinctive sweep are the same name
eligibility rule seen twice.  A personal name may not enter either: not as a
shared token and not as its own phrase.  A one-word registered firm may enter
only when its word is distinctive and it asserts an incorporated form; the
suffix is then part of the query.  A recipient whose name already contradicts
the operator's legal form cannot be corroborated by an address, so it never
spends one of the bounded award-detail slots.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple

import pytest

from pergamon.contracts import SourceProvenance
from pergamon.federal import (
    ACRONYM,
    AWARD_TYPES,
    LOCATION,
    NO_NAME,
    PAGE,
    START,
    _name_query,
    _queries,
    _tokens,
    federal,
)
from pergamon.questions import AskRequest, Coverage, Report, Row
from pergamon.research import Record, RecordCall, RecordsRequest, SourceResult
from pergamon.resolution import EntityInput, compare
from pergamon.run import Pick, Run

# The saved 50-operator cohort is evidence, not repository data: it is never
# committed, and this replay is skipped where the file is absent.
COHORT = Path(os.getenv("PERGAMON_CHICAGO_REPORT", ""))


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
    """USAspending stub: a search page per recipient text, a detail per award id."""

    def __init__(self, searches: dict[str, list[Record]], awards: dict[str, Record]):
        self.searches = searches
        self.awards = awards
        self.calls: list[RecordCall] = []

    async def read(
        self, request: RecordsRequest, request_id: str, *, columns: tuple[str, ...] = ()
    ) -> object:
        sources = []
        for call in request.calls:
            self.calls.append(call)
            if call.capability == "awards.search":
                text = str(call.options["recipient_search_text"][0])
                sources.append(_source(call, list(self.searches.get(text, []))))
            else:
                award = self.awards.get(str(call.options["award_id"]))
                sources.append(_source(call, [award] if award is not None else []))
        from pergamon.research import Evidence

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


# --- one-word registered firms ------------------------------------------------


def test_registered_one_word_firm_is_searched_with_its_incorporated_suffix():
    assert _name_query("SULLWOOD INC.") == "SULLWOOD INC"
    assert _name_query("MARCATOMA INC") == "MARCATOMA INC"
    assert _name_query("SULLWOOD, INCORPORATED") == "SULLWOOD INCORPORATED"
    # An incorporated form is what makes a single word a registered company name;
    # any other form still leaves a bare word that could be a trade name or a person.
    assert _name_query("SULLWOOD LLC") is None
    assert _name_query("SULLWOOD") is None


def test_personal_names_and_short_initialisms_stay_refused():
    assert _name_query("JOHN SMITH") is None
    # The refusal is on the name, not on the suffix: an incorporated suffix alone
    # does not turn two personal names into a company name.
    assert _name_query("JOHN SMITH INC") is None
    assert _name_query("SAM TAYLOR") is None
    # A three-letter initialism plus a suffix is measured over-full: the suffix
    # alone matches unrelated Chicago recipients on the first page.
    assert _name_query("EMC INC") is None
    assert _name_query("NGS Inc.") is None
    # Words from the measured over-full set still cannot carry a search.
    assert _name_query("AIR SERVICE LLC") is None


def test_shared_token_search_never_takes_a_personal_name():
    names = ["JOHN SMITH", "JANE SMITH", "ALPHA HEATING LLC", "BRAVO HEATING LLC"]
    queries = _queries(names)

    assert len(queries) == 1
    assert [query.token for query in queries] == ["HEATING"]
    assert queries[0].operators == [2, 3]


async def test_person_names_are_unsearched_while_a_shared_word_still_covers_firms():
    ops = [
        _op("1", "JOHN SMITH", "100 W TEST ST"),
        _op("2", "JANE SMITH", "200 W TEST ST"),
        _op("3", "NORTHSIDE HEATING LLC", "300 W TEST ST"),
        _op("4", "NORTHSIDE COOLING LLC", "400 W TEST ST"),
    ]
    fake = Fake({"NORTHSIDE": []}, {})
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {"3", "4"}
    assert _texts(fake) == ["NORTHSIDE"]
    # Both people share a surname, and neither may become a search or a credit.
    assert all(op.row.gaps["federal_award"] == NO_NAME for op in ops[:2])
    step = run.report.coverage.investigations["federal_awards"]
    assert (step.considered, step.checked, step.verified) == (4, 2, 0)


async def test_distinct_firms_are_searched_exactly_while_refusals_are_reported():
    ops = [
        _op("1", "SULLWOOD INC.", "100 W TEST ST"),
        _op("2", "MARCATOMA INC", "200 W TEST ST"),
        _op("3", "EMC INC", "300 W TEST ST"),
        _op("4", "SAM TAYLOR", "400 W TEST ST"),
    ]
    fake = Fake({}, {})
    run = _run(fake, max_calls=10)

    assert await federal(run, ops) == {"1", "2"}
    assert _texts(fake) == ["SULLWOOD INC", "MARCATOMA INC"]
    assert ops[2].row.gaps["federal_award"] == ACRONYM
    assert ops[3].row.gaps["federal_award"] == NO_NAME
    step = run.report.coverage.investigations["federal_awards"]
    assert (step.considered, step.checked, step.verified) == (4, 2, 0)

    # The bounded scope is the same as the shared sweep, suffix included.
    scope = fake.calls[0].options
    assert scope["locations"] == [LOCATION]
    assert scope["award_type_codes"] == list(AWARD_TYPES)
    assert scope["start_date"] == START
    assert scope["limit"] == PAGE


# --- detail budget ------------------------------------------------------------


async def test_contradicted_legal_form_spends_no_detail_slot(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "CORE MECHANICAL, LLC", "300 W TEST ST")
    recipient = "CORE MECHANICAL INC"
    fake = Fake(
        {"CORE MECHANICAL": [_search_row("A-1", recipient, "300 W TEST ST, CHICAGO, IL 60612")]},
        {
            "A-1": _award_row(
                "A-1",
                "GS07P-11-C-0001",
                "YSN7VWAC89M1",
                recipient,
                "300 W TEST ST, CHICAGO, IL 60612",
            )
        },
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    assert [call.capability for call in fake.calls] == ["awards.search"]
    # The rejection is the same one the award detail would have produced.
    decision = compare(
        EntityInput(name="CORE MECHANICAL, LLC"),
        EntityInput(name=recipient, address="300 W TEST ST, CHICAGO, IL 60612"),
    )
    assert decision.status == "different"
    assert op.row.gaps["federal_award"] == "Federal recipient rejected. " + decision.reason
    assert "federal_award" not in op.row.fields
    assert run.report.coverage.investigations["federal_awards"].verified == 0


async def test_a_contradicted_candidate_does_not_block_a_corroborating_one(monkeypatch):
    monkeypatch.setattr("pergamon.federal._queries", lambda names: [])
    op = _op("1", "CORE MECHANICAL, LLC", "300 W TEST ST")
    fake = Fake(
        {
            "CORE MECHANICAL": [
                _search_row("A-1", "CORE MECHANICAL INC", "300 W TEST ST, CHICAGO, IL 60612"),
                _search_row("A-2", "CORE MECHANICAL LLC", "300 W TEST ST, CHICAGO, IL 60612"),
            ]
        },
        {
            "A-2": _award_row(
                "A-2",
                "GS07P-12-C-0002",
                "ABCDEFGH1234",
                "CORE MECHANICAL LLC",
                "300 W TEST ST, CHICAGO, IL 60612",
            )
        },
    )
    run = _run(fake, max_calls=10)

    assert await federal(run, [op]) == {"1"}
    # Only the compatible recipient is read.
    assert [call.capability for call in fake.calls] == ["awards.search", "awards.get"]
    assert str(fake.calls[-1].options["award_id"]) == "A-2"
    assert op.row.fields["federal_award"].value == "GS07P-12-C-0002"
    assert "federal_award" not in op.row.gaps


# --- saved cohort -------------------------------------------------------------


@pytest.mark.skipif(not COHORT.is_file(), reason="saved 50-operator cohort not present")
async def test_saved_cohort_coverage_improves_without_reaching_personal_names():
    payload = json.loads(await asyncio.to_thread(COHORT.read_text, encoding="utf-8"))
    rows = payload["rows"]
    names = [row["fields"]["legal_name"]["value"] for row in rows]
    ops = [
        _op(
            row["fields"]["account_number"]["value"],
            row["fields"]["legal_name"]["value"],
            "1 W TEST ST",
        )
        for row in rows
    ]
    fake = Fake({}, {})
    run = _run(fake, max_calls=len(names) + 10)

    screened = await federal(run, ops)
    step = run.report.coverage.investigations["federal_awards"]

    # This cohort covered 42 of 50 names before one-word registered firms could be
    # searched. Two more names are now searched; nobody gains coverage otherwise.
    assert (len(names), step.considered, step.checked) == (50, 50, 44)
    assert len(screened) == step.checked

    texts = _texts(fake)
    searched = {
        names[i]
        for i, op in enumerate(ops)
        if op.license.record.facts["account_number"] in screened
    }
    # The two names gained here are one-word registered firms; the suffix travels
    # with the query, so a bare word cannot stand in for a company name.
    newly = {name for name in searched if len(_tokens(name)) == 1}
    assert len(newly) == 2
    for name in newly:
        assert " ".join(re.findall(r"[A-Z0-9]+", name.upper())) in texts

    # Every refusal is a real refusal: no refused name's words appear in any query.
    refused = [name for name in names if _name_query(name) is None]
    assert len(refused) == 6
    refused_words = {token for name in refused for token in _tokens(name)}
    assert not refused_words & {token for text in texts for token in _tokens(text)}
    for op in ops:
        if op.license.record.facts["legal_name"] in refused:
            assert op.row.gaps["federal_award"] in {NO_NAME, ACRONYM}
