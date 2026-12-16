"""Collecting consecutive publisher pages of one typed workflow.

`next_request` follows only the pagination a publisher itself returned - a
numbered page or offset cursor on the source that defines the page - and stops
at the workflow's schema bound. `combine` merges the collected pages into one
cited report: rows by stable key, every field and conflict citation remapped to
the concatenated sources, gaps and failed reads preserved, repeated or
contradictory rows flagged. A failure stops the collection; it is never skipped.
"""

from __future__ import annotations

from datetime import UTC, datetime
from decimal import Decimal

import pytest

from pergamon import erate
from pergamon.collection import combine, next_request
from pergamon.contracts import ErrorDetail, Page, SourceProvenance
from pergamon.errors import InvalidOptions
from pergamon.questions import Coverage, Investigation, Link, Row, Snapshot
from pergamon.research import Record, RecordCall, SourceResult
from pergamon.run import Pick
from pergamon.tables import digest, record_row
from pergamon.workflow_models import Erate, WorkflowReport, parse_workflow_request

FETCHED = datetime(2026, 12, 15, 12, 0, tzinfo=UTC)
ERATE_URL = "https://publicdata.usac.org/resource/jt8s-3q52.json"
FUNDED_URL = "https://publicdata.usac.org/resource/qdmp-ygft.json"
NO_PRIOR = "No funded 2026 FRN for this billed entity in the funding-request source."
UNREAD = "Could not check this applicant’s prior funding."


def _provenance(url: str) -> SourceProvenance:
    return SourceProvenance(source_urls=[url], fetched_at=FETCHED, upstream_status=200)


def _application(number: str, ben: str, name: str) -> Record:
    return Record(
        id=f"form470-{number}",
        kind="entity",
        title=name,
        identifiers={"application_number": number},
        facts={
            "application_number": number,
            "billed_entity_number": ben,
            "billed_entity_name": name,
            "billed_entity_city": "WIMBERLEY",
            "billed_entity_state": "TX",
            "applicant_type": "School",
            "certified_date_time": "2026-12-10T00:00:00.000",
            "allowable_contract_date": "2027-01-11T00:00:00.000",
            "rfp_identifier": False,
            "form_version": "Original",
            "form_pdf": {
                "url": "https://publicdata.usac.org/EPC/Prd/Form470/"
                f"{number}/{ben}/470-{number}-CERTIFIED.pdf"
            },
        },
    )


def _funded(frn: str, ben: str, name: str, cost: str) -> Record:
    return Record(
        id=f"frn-{frn}",
        kind="entity",
        title=name,
        identifiers={"funding_request_number": frn},
        facts={
            "funding_request_number": frn,
            "ben": ben,
            "organization_name": name,
            "funding_year": 2026,
            "form_version": "Current",
            "form_471_frn_status_name": "Funded",
            "form_471_service_type_name": "Data Transmission and/or Internet Access",
            "spin_name": "USAC",
            "service_start_date": "2026-07-01",
            "contract_expiration_date": "2027-06-30",
            "has_voluntary_extension": False,
            "total_pre_discount_costs": cost,
            "funding_commitment_request": "funding_request_number",
        },
    )


def _child(lead: Row, pick: Pick, key: str) -> Row:
    """A prior-funding row joined to its application, as erate.page_rows emits it."""
    row = pick.row()
    row.key = key
    for name in ("application_number", "billed_entity_number", "billed_entity_name"):
        cell = lead.fields.get(name)
        if cell is not None:
            row.fields["application." + name] = cell
    row.links["application"] = Link(
        status="match",
        reason=(
            "The funded FRN and the Form 470 application share billed entity number "
            f"{lead.fields['billed_entity_number'].value}."
        ),
        fields=["ben", "application.billed_entity_number"],
    )
    return row


def _erate_recipe(page: int, limit: int = 2) -> Erate:
    recipe = parse_workflow_request(
        {
            "workflow": "erate",
            "inputs": {
                "state": "TX",
                "funding_year": 2027,
                "start_date": "2026-12-08",
                "end_date": "2026-12-14",
                "page": page,
            },
            "limit": limit,
            "fresh": True,
        }
    )
    assert isinstance(recipe, Erate)
    return recipe


def _erate_page(
    page: int,
    applications: list[Record],
    *,
    total: int,
    funding: list[Record],
    limit: int = 2,
    funding_failed: bool = False,
    rows: list[Row] | None = None,
    budget_note: bool = False,
) -> WorkflowReport:
    """One finished publisher page in the shape the erate workflow returns."""
    recipe = _erate_recipe(page, limit)
    full = len(applications) == limit
    apps_call = erate.applications_call(recipe.inputs, limit)
    applications_source = SourceResult(
        call=apps_call,
        status="ok" if applications else "empty",
        provenance=_provenance(ERATE_URL),
        page=Page(next_cursor=str(page * limit) if full else None),
        page_records=len(applications),
        records=applications,
        next_call=apps_call.model_copy(
            update={"options": {**apps_call.options, "offset": page * limit}}
        )
        if full
        else None,
    )
    count_source = SourceResult(
        call=erate.applications_count_call(recipe.inputs),
        status="ok",
        provenance=_provenance(ERATE_URL),
        records=[
            Record(
                id=f"count-{page}",
                kind="observation",
                title="Matching applications",
                facts={"applications": total},
            )
        ],
    )
    bens = sorted({str(record.facts["billed_entity_number"]) for record in applications})
    funding_source = SourceResult(
        call=erate.funded_call(bens, 2026),
        status="error" if funding_failed else "ok",
        error=ErrorDetail(code="deadline_exceeded", message="timed out", retryable=True)
        if funding_failed
        else None,
        provenance=None if funding_failed else _provenance(FUNDED_URL),
        records=[] if funding_failed else funding,
    )
    leads: list[tuple[Row, bool]] = []
    if rows is None:
        rows = []
        for record in applications:
            lead = Pick(0, record).row()
            lead.key = f"form470:{record.facts['application_number']}"
            ben = str(record.facts["billed_entity_number"])
            prior = (
                []
                if funding_failed
                else [
                    pick
                    for pick in (Pick(2, funded) for funded in funding)
                    if pick.record.facts["ben"] == ben
                ]
            )
            if funding_failed:
                lead.gaps["prior_funding"] = UNREAD
            elif not prior:
                lead.gaps["prior_funding"] = NO_PRIOR
            rows.append(lead)
            for pick in prior:
                rows.append(
                    _child(lead, pick, f"frn:{pick.record.facts['funding_request_number']}")
                )
    leads = [
        (row, row.gaps.get("prior_funding") not in (NO_PRIOR, UNREAD))
        for row in rows
        if row.key.startswith("form470:")
    ]
    checked = 0 if funding_failed else len(leads)
    verified = sum(1 for _lead, has_prior in leads if has_prior) if not funding_failed else 0
    # A lead with no prior FRN was still checked; only a failed read leaves one unchecked.
    unchecked = [row.key for row, _has_prior in leads] if funding_failed else None
    limitations = [
        "Check the solicitation and amendments for deadlines. The allowable contract date "
        "concerns signing. Prior-year costs cannot establish a payment or future bid value."
    ]
    if budget_note:
        limitations.append("Call budget reached before every step ran.")
    return WorkflowReport(
        status="partial" if any(row.gaps for row in rows) or funding_failed else "complete",
        guidance="Use the cited fields only. Review missing evidence and conflicts.",
        recipe=recipe,
        sources=[applications_source, count_source, funding_source],
        rows=rows,
        coverage=Coverage(
            scope="One page of certified FCC Form 470 internet-access requests.",
            limitations=limitations,
            total=total,
            investigations={
                "prior_funding": Investigation(
                    universe="Applications on this page",
                    considered=len(leads),
                    checked=checked,
                    verified=verified,
                    unchecked_keys=unchecked,
                )
            },
        ),
        snapshot=Snapshot(
            query_hash=recipe.query_hash(),
            entries={row.key: digest(row.model_dump()) for row in rows},
            exhaustive=False,
        ),
    )


def _page_report(
    workflow: str,
    inputs: dict[str, object],
    call: RecordCall,
    *,
    record: Record,
    next_options: dict[str, object] | None = None,
) -> WorkflowReport:
    """One finished page of a market, spending or licenses workflow."""
    recipe = parse_workflow_request(
        {"workflow": workflow, "inputs": inputs, "limit": 2, "fresh": True}
    )
    source = SourceResult(
        call=call,
        status="ok",
        provenance=_provenance("https://example.publisher/api"),
        records=[record],
        next_call=call.model_copy(update={"options": {**call.options, **(next_options or {})}})
        if next_options is not None
        else None,
    )
    row = record_row(0, record)
    return WorkflowReport(
        status="complete",
        guidance="Cite the selected records with their source URLs and retrieval times.",
        recipe=recipe,
        sources=[source],
        rows=[row],
        coverage=Coverage(scope=f"One page of the {workflow} workflow."),
        snapshot=Snapshot(
            query_hash=recipe.query_hash(),
            entries={row.key: digest(row.model_dump())},
            exhaustive=False,
        ),
    )


def test_next_request_reads_the_confirmed_next_erate_page() -> None:
    page = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[_funded("F1", "B2", "LIBERTY-EYLAU ISD", "1000.25")],
    )
    following = next_request([page])
    assert isinstance(following, Erate)
    assert following.inputs.page == 2
    assert following.limit == page.recipe.limit == 2
    assert following.inputs.state == "TX"
    assert following.inputs.funding_year == 2027
    assert following.fresh is True
    assert following.query_hash() != page.recipe.query_hash()


def test_next_request_stops_where_the_publisher_ends() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[],
    )
    page2 = _erate_page(2, [_application("A3", "B3", "WACO LIBRARY")], total=3, funding=[])
    assert next_request([page1, page2]) is None
    only = _erate_page(1, [_application("A1", "B1", "PORTER SCHOOL")], total=1, funding=[])
    assert next_request([only]) is None


def test_next_request_never_invents_a_continuation() -> None:
    recipe = _erate_recipe(1)
    apps_call = erate.applications_call(recipe.inputs, 2)
    applications = [
        _application("A1", "B1", "PORTER SCHOOL"),
        _application("A2", "B2", "LIBERTY-EYLAU ISD"),
    ]
    source = SourceResult(
        call=apps_call,
        status="ok",
        provenance=_provenance(ERATE_URL),
        records=applications,
    )
    # A repeated cursor, a sliced re-read of the same page, and a changed filter
    # are all things a publisher can return that are not a next page.
    candidates = [
        apps_call.model_copy(update={"options": {**apps_call.options, "offset": 0}}),
        apps_call.model_copy(),
        apps_call.model_copy(
            update={"options": {**apps_call.options, "offset": 2, "order": "application_number"}}
        ),
    ]
    for next_call in candidates:
        page = WorkflowReport(
            status="complete",
            guidance="g",
            recipe=recipe,
            sources=[source.model_copy(update={"next_call": next_call})],
            rows=[Pick(0, applications[0]).row()],
            coverage=Coverage(scope="One page of certified FCC Form 470 requests."),
        )
        assert next_request([page]) is None


def test_next_request_stops_at_the_schema_bound() -> None:
    spending = _page_report(
        "spending",
        {"keyword": "solar", "start_date": "2024-01-01", "end_date": "2024-12-31", "page": 1000},
        RecordCall(
            provider="usaspending",
            capability="awards.search",
            options={
                "query": "solar",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "page": 1000,
                "limit": 2,
            },
        ),
        record=Record(id="award-1", kind="award", title="Solar", facts={"recipient_name": "X"}),
        next_options={"page": 1001},
    )
    assert next_request([spending]) is None
    market = _page_report(
        "market",
        {"activity": "62.01Z", "department": "75", "page": 5000},
        RecordCall(
            provider="fr-recherche-entreprises",
            capability="companies.market",
            options={"activity": "62.01Z", "department": "75", "page": 5000, "limit": 2},
        ),
        record=Record(id="fr-1", kind="organization", title="SARL", facts={"siren": "1"}),
        next_options={"page": 5001},
    )
    assert next_request([market]) is None
    licenses = _page_report(
        "licenses",
        {"site": "chicago", "query": "Starbuck", "offset": 10000},
        RecordCall(
            provider="business-licenses",
            capability="businesses.search",
            options={"site": "chicago", "query": "Starbuck", "offset": 10000, "limit": 2},
        ),
        record=Record(id="lic-1", kind="organization", title="Starbuck", facts={"license_id": "1"}),
        next_options={"offset": 10002},
    )
    assert next_request([licenses]) is None


def test_next_request_advances_market_spending_and_licenses_pages() -> None:
    market = _page_report(
        "market",
        {"activity": "62.01Z", "department": "75", "page": 1},
        RecordCall(
            provider="fr-recherche-entreprises",
            capability="companies.market",
            options={"activity": "62.01Z", "department": "75", "page": 1, "limit": 2},
        ),
        record=Record(id="fr-1", kind="organization", title="SARL", facts={"siren": "1"}),
        next_options={"page": 2},
    )
    following = next_request([market])
    assert following is not None and following.inputs.model_dump()["page"] == 2
    spending = _page_report(
        "spending",
        {"keyword": "solar", "start_date": "2024-01-01", "end_date": "2024-12-31", "page": 1},
        RecordCall(
            provider="usaspending",
            capability="awards.search",
            options={
                "query": "solar",
                "start_date": "2024-01-01",
                "end_date": "2024-12-31",
                "page": 1,
                "limit": 2,
            },
        ),
        record=Record(id="award-1", kind="award", title="Solar", facts={"recipient_name": "X"}),
        next_options={"page": 2},
    )
    following = next_request([spending])
    assert following is not None and following.inputs.model_dump()["page"] == 2
    licenses = _page_report(
        "licenses",
        {"site": "chicago", "query": "Starbuck", "offset": 0},
        RecordCall(
            provider="business-licenses",
            capability="businesses.search",
            options={"site": "chicago", "query": "Starbuck", "offset": 0, "limit": 2},
        ),
        record=Record(id="lic-1", kind="organization", title="Starbuck", facts={"license_id": "1"}),
        next_options={"offset": 2},
    )
    following = next_request([licenses])
    assert following is not None and following.inputs.model_dump()["offset"] == 2


def test_next_request_rejects_a_broken_collection() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[],
    )
    page3 = _erate_page(
        3,
        [_application("A5", "B5", "OTHER ISD"), _application("A6", "B6", "OTHER TWO")],
        total=6,
        funding=[],
    )
    other = _page_report(
        "licenses",
        {"site": "chicago", "query": "Starbuck", "offset": 0},
        RecordCall(
            provider="business-licenses",
            capability="businesses.search",
            options={"site": "chicago", "query": "Starbuck", "offset": 0, "limit": 2},
        ),
        record=Record(id="lic-1", kind="organization", title="Starbuck", facts={"license_id": "1"}),
    )
    with pytest.raises(InvalidOptions, match="at least one"):
        next_request([])
    with pytest.raises(InvalidOptions, match="consecutive"):
        next_request([page1, page3])
    with pytest.raises(InvalidOptions, match="one workflow"):
        next_request([page1, other])


def test_next_request_keeps_unpaged_workflows_single() -> None:
    recipe = parse_workflow_request(
        {"workflow": "company", "inputs": {"lei": "6354003LMZZAKOPXLX69"}, "limit": 2}
    )
    record = Record(id="lei-1", kind="entity", title="EXAMPLE GAAP parent", facts={"role": "child"})
    source = SourceResult(
        call=RecordCall(
            provider="gleif",
            capability="lei-records.parents",
            options={"lei": "6354003LMZZAKOPXLX69"},
        ),
        status="ok",
        provenance=_provenance("https://api.gleif.org/api/v1/parent-relationships"),
        records=[record],
    )
    row = record_row(0, record)
    page = WorkflowReport(
        status="complete",
        guidance="Cite the selected records with their source URLs and retrieval times.",
        recipe=recipe,
        sources=[source],
        rows=[row],
        coverage=Coverage(scope="One company parent check."),
    )
    assert next_request([page]) is None
    merged = combine([page])
    assert merged.status == "complete"
    assert merged.snapshot == page.snapshot


def test_next_request_does_not_skip_failures() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=4,
        funding=[],
    )
    failed = _erate_page(
        2,
        [_application("A3", "B3", "WACO LIBRARY"), _application("A4", "B4", "A FOURTH")],
        total=4,
        funding=[],
        funding_failed=True,
    )
    # A failed prior-funding read stops the collection until the page is re-run.
    assert next_request([page1, failed]) is None
    merged = combine([page1, failed])
    assert merged.status == "partial"
    assert any(source.error for source in merged.sources)
    assert any(
        "Page 2 kept a failed or incomplete source read" in note
        for note in merged.coverage.limitations
    )
    assert [row.key for row in merged.rows if row.gaps.get("prior_funding") == UNREAD] == [
        "form470:A3",
        "form470:A4",
    ]
    investigation = merged.coverage.investigations["prior_funding"]
    assert investigation.checked == 2 and investigation.unchecked_keys is not None


def test_combine_keeps_a_single_finished_page() -> None:
    page = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL")],
        total=1,
        funding=[_funded("F1", "B1", "PORTER SCHOOL", "500.00")],
    )
    merged = combine([page])
    assert merged.status == "complete"
    assert merged.recipe == page.recipe
    assert merged.snapshot == page.snapshot
    assert [row.key for row in merged.rows] == [row.key for row in page.rows]
    assert len(merged.sources) == len(page.sources)


def test_combine_marks_partial_while_pages_remain() -> None:
    page = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=4,
        funding=[],
    )
    merged = combine([page])
    assert merged.status == "partial"
    assert merged.snapshot == page.snapshot
    assert "Continue with inputs.page=2 and limit=2." in merged.guidance


def test_combine_merges_two_erate_pages() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[_funded("F1", "B2", "LIBERTY-EYLAU ISD", "1000.25")],
    )
    page2 = _erate_page(
        2,
        [_application("A3", "B3", "WACO LIBRARY")],
        total=3,
        funding=[_funded("F3", "B3", "WACO LIBRARY", "2000.75")],
    )
    merged = combine([page1, page2])
    kinds: dict[str, int] = {}
    for row in merged.rows:
        kind = row.key.split(":")[0]
        kinds[kind] = kinds.get(kind, 0) + 1
    assert kinds == {"form470": 3, "frn": 2}
    assert merged.status == "partial"  # A1 has no prior funded FRN.
    assert merged.snapshot is None and merged.changes is None
    assert merged.recipe == page1.recipe
    assert len(merged.sources) == len(page1.sources) + len(page2.sources) == 6
    assert merged.coverage.total == 3
    investigation = merged.coverage.investigations["prior_funding"]
    assert investigation.universe == "Applications on all collected pages"
    assert (investigation.considered, investigation.checked, investigation.verified) == (3, 3, 2)
    assert investigation.unchecked_keys is None
    total = sum(
        (
            Decimal(str(row.fields["total_pre_discount_costs"].value))
            for row in merged.rows
            if row.key.startswith("frn:")
        ),
        Decimal(0),
    )
    assert total == Decimal("3001.00")
    # Every citation from page 2 lands exactly on its own source plus the shift.
    shift = len(page1.sources)
    for original in page2.rows:
        moved = next(row for row in merged.rows if row.key == original.key)
        for name, cell in original.fields.items():
            cited = moved.fields[name]
            assert cited.source == cell.source + shift
            assert cited.record_id == cell.record_id and cited.value == cell.value
    assert "Collected 2 consecutive erate pages" in merged.guidance


def test_combine_reports_total_drift_and_shortfall() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[],
    )
    page2 = _erate_page(2, [_application("A3", "B3", "WACO LIBRARY")], total=5, funding=[])
    merged = combine([page1, page2])
    assert merged.coverage.total == 5
    assert any(
        "moved between collected pages: 3 then 5" in note for note in merged.coverage.limitations
    )
    assert any("deliver 3 distinct" in note for note in merged.coverage.limitations)
    assert merged.coverage.exhaustive is False


def test_combine_reports_a_budget_shortfall() -> None:
    page = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=4,
        funding=[],
        budget_note=True,
    )
    merged = combine([page])
    assert any("Page 1 reached its call budget" in note for note in merged.coverage.limitations)
    assert "1 of 1 pages reached their call budget" in merged.guidance


def test_combine_flags_repeated_and_contradictory_rows() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[],
    )
    # An overlapping page repeats a row it already delivered.
    repeated = _erate_page(2, [_application("A1", "B1", "PORTER SCHOOL")], total=3, funding=[])
    merged = combine([page1, repeated])
    leads = [row for row in merged.rows if row.key.startswith("form470:")]
    assert [row.key for row in leads] == ["form470:A1", "form470:A2"]
    assert any(
        "Page 2 returned row form470:A1 again" in note for note in merged.coverage.limitations
    )
    assert merged.status == "partial"
    # An overlapping page returns a different row under the same key.
    corrected = _application("A1", "B1", "PORTER GRADE SCHOOL")
    contradicting = _erate_page(2, [corrected], total=3, funding=[])
    merged = combine([page1, contradicting])
    kept = next(row for row in merged.rows if row.key == "form470:A1")
    assert kept.conflicts["title"] and kept.conflicts["billed_entity_name"]
    assert any("different row under form470:A1" in note for note in merged.coverage.limitations)
    assert merged.status == "partial"


def test_combine_names_orphan_problems() -> None:
    page1 = _erate_page(
        1,
        [_application("A1", "B1", "PORTER SCHOOL"), _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[],
    )
    lead = Pick(0, _application("A9", "B9", "ORPHAN ISD")).row()
    child = _child(lead, Pick(2, _funded("F9", "B9", "ORPHAN ISD", "10.00")), "frn:F9")
    orphan_page = _erate_page(
        2,
        [_application("A3", "B3", "WACO LIBRARY"), _application("A9", "B9", "ORPHAN ISD")],
        total=3,
        funding=[_funded("F9", "B9", "ORPHAN ISD", "10.00")],
        rows=[child],
    )
    merged = combine([page1, orphan_page])
    orphan = next(row for row in merged.rows if row.key == "frn:F9")
    assert "application" in orphan.gaps
    assert any(
        "cites an application row that is not in the collection" in note
        for note in merged.coverage.limitations
    )
    assert merged.status == "partial"


def test_conflicting_cost_on_later_page_survives_refresh_and_stays_out_of_totals():
    from pergamon.answers import answers
    from pergamon.sessions import Session

    applicant = _application("A1", "B1", "PORTER SCHOOL")
    first = _erate_page(
        1,
        [applicant, _application("A2", "B2", "LIBERTY-EYLAU ISD")],
        total=3,
        funding=[_funded("F1", "B1", "PORTER SCHOOL", "1000")],
    )
    overlap = _erate_page(
        2, [applicant], total=3, funding=[_funded("F1", "B1", "PORTER SCHOOL", "1500")]
    )
    before = Session(pages=[first])
    after = Session(pages=[first, overlap])
    assert "frn:F1" in after.changes_since(before).changed
    result = answers(after.report())
    assert result.erate_totals.prior_funding_records == 1
    assert result.erate_totals.observed_pre_discount_cost_usd is None
    assert result.erate_totals.records_without_usable_cost == 1
    assert result.rows[0].prior_cost_usd is None
    assert "Conflicting" in result.rows[0].flags["frn:F1:prior_cost"]
