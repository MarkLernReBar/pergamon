"""Offline tests for the answer projections, buyer CSV and row detail. No network."""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import JsonValue, ValidationError
from test_agent_sessions import local
from test_prospect import INPUTS, TASK, directory

from pergamon.answers import (
    ANSWER_PAGE_SIZE,
    AnswerPage,
    AnswerRow,
    RowDetail,
    answer_csv,
    answers,
    detail,
)
from pergamon.errors import InvalidOptions
from pergamon.questions import Coverage, Link, Row
from pergamon.research import Record, RecordCall, SourceProvenance, SourceResult
from pergamon.tables import csv_lines, record_row
from pergamon.workflow_models import WorkflowReport, parse_workflow_request

PROVIDER = "socrata"
FETCHED = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
SOURCE_URLS = ["https://datahub.usac.org/"]
ERATE_INPUTS = {
    "state": "TX",
    "funding_year": 2027,
    "start_date": "2026-12-08",
    "end_date": "2026-12-14",
    "page": 1,
}


def _source(
    records: list[Record], provider: str = PROVIDER, capability: str = "records.query"
) -> SourceResult:
    return SourceResult(
        call=RecordCall(provider=provider, capability=capability, options={"dataset_id": "x"}),
        status="ok" if records else "empty",
        provenance=SourceProvenance(
            source_urls=SOURCE_URLS, fetched_at=FETCHED, upstream_status=200
        ),
        records=records,
    )


def _report(
    recipe: dict[str, JsonValue],
    rows: list[Row],
    sources: list[SourceResult],
    *,
    status: str = "partial",
    total: int | None = None,
) -> WorkflowReport:
    coverage: dict[str, JsonValue] = {
        "scope": "Test scope.",
        "possible_providers": [source.call.provider for source in sources],
        "exhaustive": False,
        "limitations": [],
    }
    if total is not None:
        coverage["total"] = total
    return WorkflowReport(
        status=status,  # type: ignore[arg-type]
        guidance="Test guidance.",
        recipe=parse_workflow_request(recipe),
        rows=rows,
        sources=sources,
        coverage=Coverage.model_validate(coverage),
    )


def _app_record(number: str, ben: str, name: str = "ACME ISD", **extra: JsonValue) -> Record:
    facts: dict[str, JsonValue] = {
        "application_number": number,
        "billed_entity_number": ben,
        "billed_entity_name": name,
        "billed_entity_city": "AUSTIN",
        "billed_entity_state": "TX",
        "applicant_type": "School",
        "certified_date_time": "2026-12-14T16:44:33.000",
        "allowable_contract_date": "2027-01-11T00:00:00.000",
        "rfp_identifier": True,
        "form_version": "Current",
        "form_pdf": {
            "url": f"https://publicdata.usac.org/EPC/Prd/Form470/{number}/{ben}/form470.pdf"
        },
        **extra,
    }
    return Record(id=f"socrata:{number}", kind="entity", title=number, facts=facts)


def _frn_record(number: str, ben: str, spin: str, cost: str | None = "32052") -> Record:
    facts: dict[str, JsonValue] = {
        "funding_request_number": number,
        "ben": ben,
        "organization_name": f"Org {ben}",
        "funding_year": "2026",
        "form_version": "Current",
        "form_471_frn_status_name": "Funded",
        "form_471_service_type_name": "Data Transmission and/or Internet Access",
        "spin_name": spin,
        "service_start_date": "2026-07-01T00:00:00.000",
        "contract_expiration_date": "2027-06-30T00:00:00.000",
        "has_voluntary_extension": "No",
    }
    if cost is not None:
        facts["total_pre_discount_costs"] = cost
    return Record(id=f"socrata:{number}", kind="entity", title=number, facts=facts)


def _doc_record(app: str, ben: str, url: str, doc_id: str) -> Record:
    return Record(
        id=doc_id,
        kind="entity",
        title="Bid document",
        facts={
            "application_number": app,
            "billed_entity_number": ben,
            "rfp_documents": {"url": url},
            "rfp_upload_date": "2026-12-14T14:12:31.000",
        },
    )


def _attach(row: Row, lead: Row, *, ben_link: bool = False) -> None:
    for name in ("application_number", "billed_entity_number", "billed_entity_name"):
        cell = lead.fields.get(name)
        if cell is not None:
            row.fields["application." + name] = cell
    if ben_link:
        row.links["application"] = Link(
            status="match",
            reason="The funded FRN and the application share a billed entity number.",
            fields=["ben", "application.billed_entity_number"],
        )
    else:
        row.links["application"] = Link(
            status="match",
            reason="The publisher uploaded this attachment to this application.",
            fields=["application_number", "application.application_number"],
        )


class ErateFixture:
    """Builds an E-rate report the way erate.page_rows emits rows, offline."""

    def __init__(self) -> None:
        self.app_records: list[Record] = []
        self.hidden_records: list[Record] = []
        self.frn_records: list[tuple[str, Record]] = []
        self.doc_records: list[tuple[str, Record]] = []
        self.orphan_records: list[tuple[str, Record]] = []
        self._docs = 0

    def app(self, number: str = "270007901", ben: str = "221768", **extra: JsonValue) -> str:
        self.app_records.append(_app_record(number, ben, **extra))
        return number

    def hidden_app(self, number: str = "270099999", ben: str = "999999") -> None:
        """A cited application record with no report row, so a child can reference it."""
        self.hidden_records.append(_app_record(number, ben))

    def frn(
        self,
        app: str,
        number: str,
        ben: str = "221768",
        spin: str = "Fiber Co",
        cost: str | None = "32052",
    ) -> str:
        self.frn_records.append((app, _frn_record(number, ben, spin, cost)))
        return f"frn:{number}"

    def doc(self, app: str, ben: str = "221768", suffix: str = "a") -> str:
        self._docs += 1
        url = f"https://publicdata.usac.org/EPC/Prd/Form470/{app}/{ben}/bid-{suffix}.pdf"
        record = _doc_record(app, ben, url, f"socrata:doc-{self._docs}")
        self.doc_records.append((app, record))
        return f"rfp:{app}:bid-{suffix}.pdf"

    def orphan_doc(self, app: str, ben: str = "999999") -> str:
        """A linked attachment citing an application that has no report row."""
        self._docs += 1
        url = f"https://publicdata.usac.org/EPC/Prd/Form470/{app}/{ben}/orphan.pdf"
        record = _doc_record(app, ben, url, f"socrata:doc-{self._docs}")
        self.orphan_records.append((app, record))
        return f"rfp:{app}:orphan.pdf"

    def build(
        self, *, status: str = "partial", total: int | None = None, page: int = 1, limit: int = 20
    ) -> WorkflowReport:
        sources = [
            _source(self.app_records + self.hidden_records),
            _source([record for _, record in self.frn_records]),
            _source([record for _, record in self.doc_records + self.orphan_records]),
        ]
        rows: list[Row] = []
        leads: dict[str, Row] = {}
        for record in self.app_records:
            row = record_row(0, record)
            row.key = f"form470:{record.facts['application_number']}"
            leads[str(record.facts["application_number"])] = row
            rows.append(row)
        funded_apps: set[str] = set()
        for app_number, record in self.frn_records:
            row = record_row(1, record)
            row.key = f"frn:{record.facts['funding_request_number']}"
            _attach(row, leads[app_number], ben_link=True)
            funded_apps.add(app_number)
            rows.append(row)
        documented_apps: set[str] = set()
        for app_number, record in self.doc_records:
            row = record_row(2, record)
            row.key = (
                f"rfp:{app_number}:{str(record.facts['rfp_documents']['url']).rsplit('/', 1)[-1]}"  # noqa: E501
            )
            _attach(row, leads[app_number])
            documented_apps.add(app_number)
            rows.append(row)
        hidden_leads = {
            str(record.facts["application_number"]): record_row(0, record)
            for record in self.hidden_records
        }
        for app_number, record in self.orphan_records:
            row = record_row(2, record)
            row.key = (
                f"rfp:{app_number}:{str(record.facts['rfp_documents']['url']).rsplit('/', 1)[-1]}"  # noqa: E501
            )
            _attach(row, hidden_leads[app_number])
            rows.append(row)
        # The gaps erate.page_rows leaves on an application row.
        for app_number, lead in leads.items():
            facts = lead.fields
            if app_number not in funded_apps:
                lead.gaps["prior_funding"] = (
                    "No funded 2026 FRN for this billed entity in the funding-request source."
                )
            if facts["rfp_identifier"].value is True and app_number not in documented_apps:
                lead.gaps["bid_documents"] = (
                    "The publisher listed no readable bid attachment for this application."
                )
        recipe: dict[str, JsonValue] = {
            "workflow": "erate",
            "inputs": {**ERATE_INPUTS, "page": page},
            "limit": limit,
            "fresh": True,
            "preview": False,
        }
        return _report(recipe, rows, sources, status=status, total=total)


def test_erate_groups_one_answer_per_application() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768", billed_entity_name="KATHERINE ANNE PORTER SCHOOL")
    fixture.app("270008382", "140635", rfp_identifier=False)
    fixture.frn("270007901", "2699021380", spin="Cable One, Inc.", cost="32052")
    fixture.frn("270007901", "2699021382", spin="Network USA LLC", cost="29400.5")
    fixture.doc("270007901", suffix="a")
    fixture.doc("270007901", suffix="b")
    fixture.doc("270008382", suffix="c")
    report = fixture.build(total=30)

    page = answers(report)
    assert page.kind == "answers"
    assert page.status == "partial"
    assert page.workflow == "erate"
    assert (page.page, page.pages, page.total) == (1, 1, 2)
    assert page.unlinked == []

    first = page.rows[0]
    assert first.key == "form470:270007901"
    assert first.name == "KATHERINE ANNE PORTER SCHOOL"
    assert first.facts["billed_entity_number"] == "221768"
    assert first.url == "https://publicdata.usac.org/EPC/Prd/Form470/270007901/221768/form470.pdf"
    assert first.providers == ["Cable One, Inc.", "Network USA LLC"]
    assert first.prior_cost_usd == "61452.50"
    assert first.prior_funding_records == 2
    assert first.documents == 2
    assert first.flags == {}

    second = page.rows[1]
    assert second.prior_cost_usd is None
    assert second.prior_funding_records == 0
    assert second.documents == 1
    assert second.flags["prior_funding"] == (
        "No funded 2026 FRN for this billed entity in the funding-request source."
    )
    # The query window continues past this saved page, so the next action is stated.
    assert page.next_search is not None
    assert page.next_search["inputs"]["page"] == 2  # type: ignore[index]


def test_erate_pagination_slices_answer_rows() -> None:
    fixture = ErateFixture()
    for index in range(7):
        fixture.app(f"27000{index:03d}", str(900000 + index))
    report = fixture.build()

    page_one = answers(report, 1)
    assert (page_one.total, page_one.pages) == (7, 2)
    assert [row.key for row in page_one.rows] == [f"form470:27000{index:03d}" for index in range(5)]
    page_two = answers(report, 2)
    assert [row.key for row in page_two.rows] == [
        f"form470:27000{index:03d}" for index in range(5, 7)
    ]
    with pytest.raises(InvalidOptions, match="Page must be between"):
        answers(report, 3)
    with pytest.raises(InvalidOptions, match="Page must be between"):
        answers(report, 0)


def test_erate_shared_ben_flags_and_never_double_counts() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.app("270008382", "221768")
    fixture.frn("270007901", "2699021380", spin="Fiber Co", cost="1000")
    fixture.frn("270007901", "2699021382", spin="Radio Co", cost="2000.25")
    report = fixture.build()

    page = answers(report)
    first, second = page.rows
    assert first.prior_cost_usd == "3000.25"
    assert first.prior_funding_records == 2
    assert second.prior_cost_usd is None
    assert second.prior_funding_records == 0
    for row in (first, second):
        assert "shared_ben" in row.flags
    assert "221768" in first.flags["shared_ben"]
    total = sum(
        (Decimal(row.prior_cost_usd) for row in page.rows if row.prior_cost_usd), Decimal(0)
    )
    assert total == Decimal("3000.25")
    assert page.erate_totals.applications == 2
    assert page.erate_totals.applications_with_linked_funding == 1
    assert page.erate_totals.observed_pre_discount_cost_usd == "3000.25"


def test_erate_excludes_unlinked_children_but_reports_them() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.hidden_app("270099999", "999999")
    fixture.doc("270007901", suffix="a")
    fixture.orphan_doc("270099999")
    report = fixture.build()
    # An attachment the publisher listed but whose link was never confirmed.
    unresolved = next(row for row in report.rows if row.key == "rfp:270007901:bid-a.pdf")
    unresolved.links["application"] = Link(
        status="unresolved",
        reason="Fixture: the publisher listed no matching upload.",
        fields=["application_number", "application.application_number"],
    )

    page = answers(report)
    assert page.rows[0].documents == 0
    assert set(page.unlinked) == {"rfp:270099999:orphan.pdf", unresolved.key}


def test_erate_missing_cost_stays_unknown_and_flagged() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.frn("270007901", "2699021380", spin="Fiber Co", cost=None)
    fixture.frn("270007901", "2699021382", spin="Radio Co", cost="1000.25")
    report = fixture.build()

    row = answers(report).rows[0]
    assert answers(report).erate_totals.records_without_usable_cost == 1
    assert row.prior_cost_usd == "1000.25"
    assert row.prior_funding_records == 2
    assert row.flags["frn:2699021380:prior_cost"] == (
        "No usable total_pre_discount_costs value was published for this FRN; "
        "it is excluded from the summed prior cost."
    )


def test_erate_costs_sum_with_decimal_precision() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.frn("270007901", "2699021380", spin="A", cost="0.1")
    fixture.frn("270007901", "2699021382", spin="B", cost="0.2")
    report = fixture.build()
    assert answers(report).rows[0].prior_cost_usd == "0.30"


def test_detail_returns_group_for_primary_and_child_keys() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.frn("270007901", "2699021380", spin="Fiber Co", cost="32052")
    fixture.doc("270007901", suffix="a")
    report = fixture.build()

    primary = detail(report, "form470:270007901")
    assert primary.kind == "detail"
    assert primary.requested == primary.key == "form470:270007901"
    assert [row.key for row in primary.rows] == [
        "form470:270007901",
        "frn:2699021380",
        "rfp:270007901:bid-a.pdf",
    ]
    # Citations are reindexed: the frn row's own facts cite reindexed source 1.
    assert primary.rows[1].fields["ben"].source == 1
    assert len(primary.sources) == 3

    child = detail(report, "frn:2699021380")
    assert child.requested == "frn:2699021380"
    assert child.key == "form470:270007901"
    assert [row.key for row in child.rows] == [row.key for row in primary.rows]

    with pytest.raises(InvalidOptions, match="Unknown detail key"):
        detail(report, "form470:404")


def test_detail_covers_an_unlinked_row_on_its_own() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768")
    fixture.hidden_app("270099999", "999999")
    orphan_key = fixture.orphan_doc("270099999")
    report = fixture.build()

    opened = detail(report, orphan_key)
    assert opened.requested == opened.key == orphan_key
    assert [row.key for row in opened.rows] == [orphan_key]
    # The row cites its own record (reindexed 0) and the absent application's record (1).
    assert opened.rows[0].fields["rfp_documents"].source == 0
    assert opened.rows[0].fields["application.application_number"].source == 1
    assert len(opened.sources) == 2


def test_erate_csv_is_one_spreadsheet_safe_row_per_application() -> None:
    fixture = ErateFixture()
    fixture.app("270007901", "221768", billed_entity_name="=-Board Formula ISD")
    fixture.app("270008382", "140635", rfp_identifier=False)
    fixture.frn("270007901", "2699021380", spin="Cable One, Inc.", cost="32052")
    fixture.frn("270007901", "2699021382", spin="Network USA LLC", cost="29400.5")
    fixture.doc("270007901", suffix="a")
    fixture.doc("270007901", suffix="b")
    report = fixture.build(total=30)

    text = answer_csv(report)
    rows = list(csv.reader(io.StringIO(text, newline="")))
    assert len(rows) == 3  # header + one row per application
    header, first, second = rows[0], rows[1], rows[2]
    index = {name: position for position, name in enumerate(header)}
    for column in (
        "application_number",
        "billed_entity_number",
        "prior_providers",
        "prior_cost_usd_before_discounts",
        "bid_documents",
        "bid_document_links",
        "filing_link",
        "missing_evidence",
        "conflicting_evidence",
        "record_citations",
        "research_status",
        "scope",
    ):
        assert column in index

    first_row = dict(zip(header, first, strict=True))
    assert first_row["application_number"] == "270007901"
    assert first_row["billed_entity_number"] == "221768"
    assert first_row["prior_providers"] == "Cable One, Inc.; Network USA LLC"
    assert first_row["prior_cost_usd_before_discounts"] == "61452.50"
    assert first_row["prior_funding_records"] == "2"
    assert first_row["bid_documents"] == "2"
    assert first_row["prior_funding_year"] == "2026"
    assert "form470.pdf" in first_row["filing_link"]
    assert first_row["bid_document_links"].count("bid-") == 2
    # A name that Excel would read as a formula arrives as text.
    assert first_row["billed_entity_name"] == "'=-Board Formula ISD"
    citations = json.loads(first_row["record_citations"])
    app_citation = citations["form470:270007901"][0]
    assert app_citation["provider"] == PROVIDER
    assert app_citation["source_urls"] == SOURCE_URLS
    assert app_citation["fields"]["billed_entity_number"] == "facts.billed_entity_number"
    assert first_row["research_status"] == "partial"
    assert first_row["scope"] == "Test scope."

    second_row = dict(zip(header, second, strict=True))
    assert json.loads(second_row["missing_evidence"])["prior_funding"].startswith("No funded")
    assert second_row["prior_cost_usd_before_discounts"] == ""


def test_other_workflows_get_the_normal_cited_csv() -> None:
    report = _hiring_report()
    assert answer_csv(report) == "".join(csv_lines(report))


def test_hiring_answers_surface_the_quote() -> None:
    report = _hiring_report()
    page = answers(report)
    assert page.workflow == "hiring"
    assert page.total == 2
    first = page.rows[0]
    assert first.key == "greenhouse:1"
    assert first.name == "Senior Engineer"
    assert first.url == "https://boards.greenhouse.io/stripe/jobs/1"
    assert first.facts["compensation"] == {
        "minimum": 150000.0,
        "maximum": 210000.0,
        "currency": "USD",
        "interval": "year",
    }
    assert first.providers == []
    assert first.prior_cost_usd is None
    assert first.documents is None
    assert first.prior_funding_records is None


def _hiring_report() -> WorkflowReport:
    records = [
        Record(
            id="greenhouse:1",
            kind="job_posting",
            title="Senior Engineer",
            url="https://boards.greenhouse.io/stripe/jobs/1",
            facts={
                "organization": "Stripe",
                "locations": ["Seattle"],
                "employment_type": "Full-time",
                "compensation": {
                    "minimum": 150000.0,
                    "maximum": 210000.0,
                    "currency": "USD",
                    "interval": "year",
                },
                "posted_at": "2026-12-01T00:00:00.000",
                "description": "long description " * 40,
            },
        ),
        Record(
            id="greenhouse:2",
            kind="job_posting",
            title="Staff Engineer",
            url="https://boards.greenhouse.io/stripe/jobs/2",
            facts={"organization": "Stripe", "employment_type": "Full-time"},
        ),
    ]
    rows = [record_row(0, record) for record in records]
    return _report(
        {
            "workflow": "hiring",
            "inputs": {"provider": "greenhouse", "board": "stripe"},
            "limit": 3,
            "fresh": True,
            "preview": False,
        },
        rows,
        [_source(records, provider="greenhouse", capability="jobs.list")],
        status="complete",
    )


def test_company_answers_group_parent_evidence() -> None:
    report = _company_report()
    page = answers(report)
    assert page.workflow == "company"
    assert page.total == 1
    assert page.unlinked == []
    row = page.rows[0]
    assert row.key == "gleif:6354003LMZZAKOPXLX69"
    assert row.name == "ACME INDUSTRIES BV"
    assert row.facts["parents"]["direct"] == {
        "status": "parent_reported",
        "lei": "549300160IKVV37OON52",
    }
    assert row.facts["parents"]["ultimate"] == {
        "status": "parent_reported",
        "name": "ACME GROUP HOLDING BV",
        "lei": "549300160IKVV37OON52",
    }
    assert any(flag.endswith(":parent") for flag in row.flags)

    opened = detail(report, "gleif:direct-parent:6354003LMZZAKOPXLX69")
    assert opened.requested == "gleif:direct-parent:6354003LMZZAKOPXLX69"
    assert opened.key == "gleif:6354003LMZZAKOPXLX69"
    assert [row.key for row in opened.rows] == [
        "gleif:6354003LMZZAKOPXLX69",
        "gleif:direct-parent:6354003LMZZAKOPXLX69",
        "gleif:ultimate-parent:6354003LMZZAKOPXLX69",
    ]


def test_company_candidates_stay_flat() -> None:
    records = [
        Record(
            id="gleif:11111111111111111111",
            kind="organization",
            title="ACME INDUSTRIES BV",
            facts={"legal_name": "ACME INDUSTRIES BV", "jurisdiction": "NL"},
            identifiers={"lei": "11111111111111111111"},
        ),
        Record(
            id="gleif:22222222222222222222",
            kind="organization",
            title="ACME HOLDING BV",
            facts={"legal_name": "ACME HOLDING BV", "jurisdiction": "NL"},
            identifiers={"lei": "22222222222222222222"},
        ),
    ]
    rows = [record_row(0, record) for record in records]
    for row in rows:
        row.gaps["selection"] = "Candidate only. No parent relationship was attributed."
    report = _report(
        {
            "workflow": "company",
            "inputs": {"legal_name": "acme industries bv"},
            "limit": 3,
            "fresh": True,
            "preview": False,
        },
        rows,
        [_source(records, provider="gleif", capability="lei-records.search")],
    )
    page = answers(report)
    assert page.total == 2
    assert page.rows[0].flags["selection"].startswith("Candidate only")


def _company_report() -> WorkflowReport:
    child = Record(
        id="gleif:6354003LMZZAKOPXLX69",
        kind="organization",
        title="Acme Industries BV",
        facts={
            "name": "Acme Industries BV",
            "legal_name": "ACME INDUSTRIES BV",
            "jurisdiction": "NL",
            "role": "child",
            "status": "ACTIVE",
        },
        identifiers={"lei": "6354003LMZZAKOPXLX69"},
    )
    parent = Record(
        id="gleif:549300160IKVV37OON52",
        kind="organization",
        title="ACME GROUP HOLDING BV",
        facts={"name": "Acme Group Holding BV", "role": "parent", "jurisdiction": "NL"},
        identifiers={"lei": "549300160IKVV37OON52"},
    )
    direct = Record(
        id="gleif:direct-parent:6354003LMZZAKOPXLX69",
        kind="entity",
        title="Direct accounting parent of 6354003LMZZAKOPXLX69: parent_reported",
        facts={
            "role": "direct",
            "status": "parent_reported",
            "child_lei": "6354003LMZZAKOPXLX69",
            "parent_lei": "549300160IKVV37OON52",
        },
    )
    ultimate = Record(
        id="gleif:ultimate-parent:6354003LMZZAKOPXLX69",
        kind="entity",
        title="Ultimate accounting parent of 6354003LMZZAKOPXLX69: parent_reported",
        facts={
            "role": "ultimate",
            "status": "parent_reported",
            "child_lei": "6354003LMZZAKOPXLX69",
            "parent_lei": "549300160IKVV37OON52",
        },
    )
    sources = [
        _source([child], provider="gleif", capability="lei-records.get"),
        _source([parent, direct, ultimate], provider="gleif", capability="lei-records.parents"),
    ]
    child_row = record_row(0, child)
    direct_row = record_row(1, direct)
    ultimate_row = record_row(1, ultimate)
    for row in (direct_row, ultimate_row):
        for name, cell in child_row.fields.items():
            row.fields["child." + name] = cell
        row.links["child"] = Link(
            status="match",
            reason="The relationship names the requested LEI.",
            fields=["child_lei", "child.identifiers"],
        )
    parent_row = record_row(1, parent)
    for name, cell in parent_row.fields.items():
        ultimate_row.fields["parent." + name] = cell
    ultimate_row.links["parent"] = Link(
        status="match",
        reason="The LEI in the relationship matches the parent register entry.",
        fields=["parent_lei", "parent.identifiers"],
    )
    direct_row.gaps["parent"] = "The reported parent LEI has no readable register entry."
    return _report(
        {
            "workflow": "company",
            "inputs": {"lei": "6354003LMZZAKOPXLX69"},
            "limit": 5,
            "fresh": True,
            "preview": False,
        },
        [child_row, direct_row, ultimate_row],
        sources,
        status="complete",
    )


def test_answers_refuse_statuses_without_answers() -> None:
    fixture = ErateFixture()
    with pytest.raises(InvalidOptions, match="not a result"):
        answers(fixture.build(status="failed"))
    with pytest.raises(InvalidOptions, match="not a result"):
        detail(fixture.build(status="failed"), "form470:270007901")

    empty = fixture.build(status="empty")
    page = answers(empty)
    assert (page.status, page.total, page.rows, page.pages) == ("empty", 0, [], 1)
    with pytest.raises(InvalidOptions, match="No Form 470 application rows"):
        answer_csv(empty)


def test_answer_models_reject_unknown_fields() -> None:
    with pytest.raises(ValidationError, match="extra"):
        AnswerRow.model_validate({"key": "form470:1", "surprise": True})
    with pytest.raises(ValidationError, match="extra"):
        AnswerPage.model_validate({"status": "partial", "unexpected": True})
    with pytest.raises(ValidationError, match="extra"):
        RowDetail.model_validate(
            {
                "status": "partial",
                "workflow": "erate",
                "key": "form470:1",
                "requested": "form470:1",
                "rows": [],
                "sources": [],
                "coverage": {"scope": "s"},
                "surprise": True,
            }
        )


def test_answers_over_a_large_report_without_snapshot() -> None:
    fixture = ErateFixture()
    for index in range(140):
        number = f"27010{index:03d}"
        fixture.app(number, str(800000 + index))
        fixture.frn(number, f"2699{index:07d}", spin=f"Provider {index % 7}", cost="1234.56")
        for suffix in "abcdef":
            fixture.doc(number, suffix=suffix)
    report = fixture.build()
    assert report.snapshot is None
    assert len(report.rows) == 140 * 8

    page = answers(report, 1)
    assert (page.total, page.pages, len(page.rows)) == (140, 28, ANSWER_PAGE_SIZE)
    spot = answers(report, 3).rows[0]
    assert spot.prior_cost_usd == "1234.56"
    assert spot.prior_funding_records == 1
    assert spot.documents == 6
    assert answer_csv(report).count("\n") == 141


def test_a_wide_row_keeps_what_matters_and_names_the_rest() -> None:
    """The place in the alphabet does not decide what is shown. A long value may still matter."""
    dims: dict[str, JsonValue] = {"unit": "homes", "relation": "managed", "quote": "q" * 360}
    facts: dict[str, JsonValue] = {
        "zebra": "z",
        "note": "n" * 300,
        **{f"a{number:02}": "x" * 200 for number in range(30)},
        "website": "https://example.org/",
        "dimensions": dims,
        "contact.1.name": "y" * 300,
    }
    record = Record(id="wide", kind="entity", title="Wide", facts=facts)
    recipe: dict[str, JsonValue] = {
        "workflow": "monitor",
        "inputs": {"calls": [{"provider": PROVIDER, "capability": "records.query", "options": {}}]},
    }
    [row] = answers(_report(recipe, [record_row(0, record)], [_source([record])])).rows
    assert row.facts["website"] and row.facts["dimensions"] == dims and row.facts["zebra"] == "z"
    assert len(json.dumps(row.facts)) < 3_200
    left = facts.keys() - row.facts.keys()
    assert row.not_shown and "note" in row.not_shown.names
    assert len(row.not_shown.names) + (row.not_shown.more or 0) == len(left) - 1
    # An answer about one person must not name the fields of the others.
    assert "contact.1.name" in left and "contact" not in row.not_shown.model_dump_json()
    assert "detail" in row.not_shown.read


def test_an_answer_about_one_person_names_each_company_field_that_it_takes_away(
    settings, tmp_path
) -> None:
    settings.session_dir = tmp_path
    with local(settings, directory) as client:
        ordinary = client.agent({"query": TASK, "preview": False})
        row = client.agent(ordinary.citation).detail.rows[0]
        inputs = {**INPUTS, "person_name": row.fields["contact.1.name"].value}
        asked = {"query": "workflow prospect", "inputs": inputs, "preview": False}
        [shown] = client.agent(asked).result.rows
    company = {name for name in row.fields if not name.startswith("contact.")}
    assert "phone" in company and "phone" not in shown.facts
    assert {*shown.not_shown.names} == company - shown.facts.keys() - {"id", "title", "url"}
