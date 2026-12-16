"""Answer actions and record provenance over saved reports. Mocked publishers only."""

from __future__ import annotations

from datetime import UTC, datetime

import httpx
from fastapi.testclient import TestClient
from pydantic import JsonValue

from pergamon.agent import AgentRequest
from pergamon.answers import (
    _ACTION_LIMIT,
    _PROVENANCE_LIMIT,
    answers,
)
from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.http import HttpGateway
from pergamon.planning import PlanRequest, build_plan
from pergamon.providers.hiring_sources import ContractsFinderAdapter
from pergamon.questions import Coverage, Link, Row
from pergamon.registry import ProviderRegistry
from pergamon.research import Record, RecordCall, SourceProvenance, SourceResult
from pergamon.tables import record_row
from pergamon.workflow_models import WorkflowReport, parse_workflow_request

NOTICE_ID = "11111111-2222-4333-8444-555555555555"
NOTICE_URL = f"https://www.contractsfinder.service.gov.uk/Notice/{NOTICE_ID}"
RELEASE_URL = (
    f"https://www.contractsfinder.service.gov.uk/Published/Notice/releases/{NOTICE_ID}.json"
)
FETCHED = datetime(2026, 12, 15, 12, 0, 0, tzinfo=UTC)
SEARCH_CALL: dict[str, JsonValue] = {
    "provider": "contracts-finder",
    "capability": "notices.search",
    "options": {"keyword": "software"},
}
BUYER_CALL: dict[str, JsonValue] = {
    "provider": "contracts-finder",
    "capability": "notices.buyer_contacts",
    "options": {"notice_id": NOTICE_ID},
}
BUYER_ACTION = {
    "topic": "agent",
    "query": "workflow monitor",
    "inputs": {"calls": [BUYER_CALL]},
    "preview": True,
}
RUN = "/v1/workflows/run"
MONITOR_RECIPE: dict[str, JsonValue] = {
    "workflow": "monitor",
    "inputs": {"calls": [SEARCH_CALL]},
    "limit": 3,
    "preview": False,
}


def _source(
    records: list[Record], provider: str = "contracts-finder", capability: str = "notices.search"
) -> SourceResult:
    return SourceResult(
        call=RecordCall(provider=provider, capability=capability, options={"dataset_id": "x"}),
        status="ok" if records else "empty",
        provenance=SourceProvenance(
            source_urls=[NOTICE_URL], fetched_at=FETCHED, upstream_status=200
        ),
        records=records,
    )


def _report(
    recipe: dict[str, JsonValue], rows: list[Row], sources: list[SourceResult]
) -> WorkflowReport:
    return WorkflowReport(
        status="complete",
        guidance="Test guidance.",
        recipe=parse_workflow_request(recipe),
        rows=rows,
        sources=sources,
        coverage=Coverage.model_validate(
            {
                "scope": "Test scope.",
                "possible_providers": sorted({s.call.provider for s in sources}),
                "exhaustive": False,
                "limitations": [],
            }
        ),
    )


def _notice_record(detail: ExecuteRequest | None = None, **extra: JsonValue) -> Record:
    return Record(
        id=f"contracts-finder:{NOTICE_ID}",
        kind="document",
        title="Surveying Equipment",
        url=NOTICE_URL,
        facts={
            "published_at": "2026-12-04T11:31:11Z",
            "buyer": "Example Borough Council",
            "buyer_notice_id": NOTICE_ID,
            **extra,
        },
        related=[
            ExecuteRequest(
                provider="contracts-finder",
                capability="notices.buyer_contacts",
                options={"notice_id": NOTICE_ID},
            )
        ],
        detail=detail,
    )


def test_notice_answer_offers_the_generated_buyer_contacts_action() -> None:
    record = _notice_record()
    report = _report(MONITOR_RECIPE, [record_row(0, record)], [_source([record])])
    page = answers(report)
    row = page.rows[0]
    [action] = row.actions
    assert action.model_dump() == BUYER_ACTION
    # The action is consumable verbatim: an agent accepts it as an agent request.
    AgentRequest.model_validate(action.model_dump())
    [entry] = row.provenance
    assert entry.model_dump() == {
        "record_id": f"contracts-finder:{NOTICE_ID}",
        "provider": "contracts-finder",
        "kind": "document",
        "url": NOTICE_URL,
        "fetched_at": FETCHED.isoformat(),
        "published_at": "2026-12-04T11:31:11Z",
    }


def test_buyer_contacts_record_is_an_organization_not_a_person() -> None:
    record = Record(
        id=f"contracts-finder:{NOTICE_ID}:GB-CFS-1",
        kind="organization",
        title="Example Borough Council",
        url=RELEASE_URL,
        identifiers={"ocds_party_id": "GB-CFS-1", "notice_id": NOTICE_ID},
        facts={
            "contact_email": "procurement@council.example",
            "contact_email_domain": "council.example",
            "published_at": "2026-01-02T10:00:00+00:00",
        },
    )
    report = _report(
        {"workflow": "monitor", "inputs": {"calls": [BUYER_CALL]}, "limit": 3, "preview": False},
        [record_row(0, record)],
        [_source([record], capability="notices.buyer_contacts")],
    )
    row = answers(report).rows[0]
    assert row.name == "Example Borough Council"
    [entry] = row.provenance
    assert entry.model_dump() == {
        "record_id": f"contracts-finder:{NOTICE_ID}:GB-CFS-1",
        "provider": "contracts-finder",
        "kind": "organization",
        "url": RELEASE_URL,
        "fetched_at": FETCHED.isoformat(),
        "published_at": "2026-01-02T10:00:00+00:00",
    }
    assert row.actions == []


def test_the_action_dict_plans_immediately_as_workflow_monitor(settings: Settings) -> None:
    offline = httpx.MockTransport(lambda request: httpx.Response(404))
    app = create_app(settings, http_transport=offline, resolve_dns=False)
    plan = build_plan(
        app.state.registry,
        PlanRequest(task="workflow monitor", inputs=BUYER_ACTION["inputs"]),
        enable_ask=False,
    )
    assert plan.workflow is not None and plan.workflow.status == "ready"
    assert plan.workflow.research is not None
    assert plan.workflow.research.query == "monitor"
    [planned] = plan.workflow.research.inputs["calls"]  # type: ignore[index]
    assert (planned["provider"], planned["capability"], planned["options"]) == (
        "contracts-finder",
        "notices.buyer_contacts",
        {"notice_id": NOTICE_ID},
    )


def _search_payload() -> dict[str, JsonValue]:
    return {
        "hitCount": 1,
        "noticeList": [
            {
                "item": {
                    "id": NOTICE_ID,
                    "noticeIdentifier": "C4N124672639",
                    "title": "Surveying Equipment",
                    "organisationName": "Example Borough Council",
                    "publishedDate": "2026-12-04T11:31:11Z",
                    "deadlineDate": "2026-12-18T18:49:00Z",
                    "noticeStatus": "Open",
                    "noticeType": "Contract",
                    "regionText": "Any region",
                    "cpvCodes": "71356100",
                    "valueHigh": 500000,
                    "description": "<p>Survey equipment</p>",
                }
            }
        ],
    }


def _release_payload() -> dict[str, JsonValue]:
    return {
        "uri": RELEASE_URL,
        "publishedDate": "2026-01-02T10:00:00+00:00",
        "license": "http://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "publicationPolicy": "https://www.gov.uk/government/publications/open-contracting",
        "releases": [
            {
                "ocid": "ocds-b5fd17-example",
                "id": f"{NOTICE_ID}-100001",
                "date": "2026-01-02T10:00:00+00:00",
                "tag": ["planning"],
                "buyer": {"id": "GB-CFS-1", "name": "Example Borough Council"},
                "tender": {"id": "EXB001-DN1-2", "title": "Example waste collection"},
                "parties": [
                    {
                        "id": "GB-CFS-1",
                        "name": "Example Borough Council",
                        "contactPoint": {
                            "name": "Procurement Team",
                            "email": "procurement@council.example",
                            "telephone": "+44 0000 000000",
                        },
                        "details": {"url": "https://council.example/"},
                        "roles": ["buyer"],
                    },
                    {
                        "id": "GB-COH-9",
                        "name": "Example Supplier Ltd",
                        "contactPoint": {"email": "sales@supplier.example"},
                        "roles": ["supplier"],
                    },
                ],
            }
        ],
    }


def _handler(request: httpx.Request) -> httpx.Response:
    if request.method == "POST" and request.url.path == "/api/rest/2/search_notices/json":
        return httpx.Response(200, json=_search_payload())
    if request.method == "GET" and request.url.path == f"/Published/Notice/releases/{NOTICE_ID}.json":  # noqa: E501
        return httpx.Response(200, json=_release_payload())
    return httpx.Response(404)


def test_buyer_contacts_action_runs_against_the_mocked_publisher(settings: Settings) -> None:
    app = create_app(
        settings, http_transport=httpx.MockTransport(_handler), resolve_dns=False
    )
    with TestClient(app) as client:
        run = client.post(
            RUN,
            json={"workflow": "monitor", "inputs": {"calls": [SEARCH_CALL]}, "limit": 3},
        ).raise_for_status()
        page = answers(
            WorkflowReport.model_validate(run.json()).revalidated(), registry=app.state.registry
        )
        [action] = page.rows[0].actions
        assert action.model_dump() == BUYER_ACTION
        AgentRequest.model_validate(action.model_dump())

        executed = client.post(
            RUN, json={"workflow": "monitor", "inputs": action.inputs, "limit": 3}
        ).raise_for_status()
        contact_page = answers(
            WorkflowReport.model_validate(executed.json()).revalidated(),
            registry=app.state.registry,
        )
    row = contact_page.rows[0]
    assert row.name == "Example Borough Council"
    [entry] = row.provenance
    assert entry.model_dump() == {
        "record_id": f"contracts-finder:{NOTICE_ID}:GB-CFS-1",
        "provider": "contracts-finder",
        "kind": "organization",
        "url": RELEASE_URL,
        "fetched_at": entry.fetched_at,
        "published_at": "2026-01-02T10:00:00Z",
    }
    assert entry.fetched_at is not None
    assert row.facts["contact_email"] == "procurement@council.example"
    assert row.facts["contact_email_domain"] == "council.example"
    assert row.facts["contact_scope"].startswith("published on this notice only")
    # A buyer contact point is an organization mailbox; the person name stays unpublished.
    serialized = row.model_dump_json()
    assert "Procurement Team" not in serialized and "+44 0000" not in serialized
    assert "supplier.example" not in serialized
    assert row.actions == []


def test_related_reads_precede_the_record_detail() -> None:
    record = _notice_record(
        detail=ExecuteRequest(
            provider="contracts-finder",
            capability="notices.search",
            options={"keyword": "software"},
        ),
    )
    report = _report(MONITOR_RECIPE, [record_row(0, record)], [_source([record])])
    row = answers(report).rows[0]
    # The record's own related reads come first, then its detail read.
    offers = [
        (call["capability"], call["options"])
        for action in row.actions
        for call in action.inputs["calls"]  # type: ignore[index]
    ]
    assert offers == [
        ("notices.buyer_contacts", {"notice_id": NOTICE_ID}),
        ("notices.search", {"keyword": "software"}),
    ]
    assert len(row.provenance) == 1


def test_grouped_answer_dedupes_shared_records_and_actions() -> None:
    """One record cited by several rows of one answer yields one action and one provenance."""
    child = Record(
        id="gleif:6354003LMZZAKOPXLX69",
        kind="organization",
        title="ACME INDUSTRIES BV",
        facts={"legal_name": "ACME INDUSTRIES BV", "role": "child", "jurisdiction": "NL"},
        identifiers={"lei": "6354003LMZZAKOPXLX69"},
    )
    direct = Record(
        id="gleif:direct-parent:6354003LMZZAKOPXLX69",
        kind="entity",
        title="Direct accounting parent",
        facts={
            "role": "direct",
            "status": "parent_reported",
            "child_lei": "6354003LMZZAKOPXLX69",
            "parent_lei": "549300160IKVV37OON52",
        },
        related=[
            ExecuteRequest(
                provider="gleif",
                capability="lei-records.get",
                options={"lei": "549300160IKVV37OON52"},
            )
        ],
    )
    sources = [
        _source([child], provider="gleif", capability="lei-records.get"),
        _source([direct], provider="gleif", capability="lei-records.parents"),
    ]
    child_row = record_row(0, child)
    direct_row = record_row(1, direct)
    for name, cell in child_row.fields.items():
        direct_row.fields["child." + name] = cell
    direct_row.links["child"] = Link(
        status="match",
        reason="The relationship names the requested LEI.",
        fields=["child_lei", "child.identifiers"],
    )
    report = _report(
        {
            "workflow": "company",
            "inputs": {"lei": "6354003LMZZAKOPXLX69"},
            "limit": 5,
            "preview": False,
        },
        [child_row, direct_row],
        sources,
    )
    row = answers(report).rows[0]
    assert [entry.record_id for entry in row.provenance] == [
        "gleif:6354003LMZZAKOPXLX69",  # cited by the primary row and re-cited as child.*
        "gleif:direct-parent:6354003LMZZAKOPXLX69",
    ]
    [action] = row.actions
    assert action.model_dump() == {
        "topic": "agent",
        "query": "workflow monitor",
        "inputs": {
            "calls": [
                {
                    "provider": "gleif",
                    "capability": "lei-records.get",
                    "options": {"lei": "549300160IKVV37OON52"},
                }
            ]
        },
        "preview": True,
    }


def test_unregistered_reads_are_not_offered_when_a_registry_is_given(
    settings: Settings,
) -> None:
    record = _notice_record()
    record.related.append(
        ExecuteRequest(provider="unregistered", capability="records.query", options={})
    )
    report = _report(MONITOR_RECIPE, [record_row(0, record)], [_source([record])])
    offline = httpx.MockTransport(lambda request: httpx.Response(404))
    registry = ProviderRegistry(
        [ContractsFinderAdapter(HttpGateway(settings, transport=offline, resolve_dns=False))]
    )
    assert len(answers(report).rows[0].actions) == 2
    [action] = answers(report, registry=registry).rows[0].actions
    assert action.model_dump() == BUYER_ACTION


def _erate_app(number: str, ben: str, **extra: JsonValue) -> Record:
    return Record(
        id=f"socrata:{number}",
        kind="entity",
        title=number,
        facts={
            "application_number": number,
            "billed_entity_number": ben,
            "billed_entity_name": "ACME ISD",
            "billed_entity_city": "AUSTIN",
            "billed_entity_state": "TX",
            "applicant_type": "School",
            "rfp_identifier": True,
            "form_pdf": {"url": f"https://publicdata.usac.org/EPC/Prd/Form470/{number}/{ben}/x.pdf"},
            **extra,
        },
    )


def _erate_frn(number: str, ben: str, spin: str) -> Record:
    return Record(
        id=f"socrata:{number}",
        kind="entity",
        title=number,
        facts={
            "funding_request_number": number,
            "ben": ben,
            "spin_name": spin,
            "total_pre_discount_costs": "32052",
        },
    )


def _erate_doc(app: str, ben: str, suffix: str, index: int) -> Record:
    return Record(
        id=f"socrata:doc-{index}",
        kind="entity",
        title="Bid document",
        facts={
            "application_number": app,
            "billed_entity_number": ben,
            "rfp_documents": {"url": f"https://publicdata.usac.org/EPC/Prd/Form470/{app}/{ben}/bid-{suffix}.pdf"},
        },
    )


def _erate_report(docs: int) -> tuple[WorkflowReport, list[Record]]:
    """One application with a linked FRN and many bid documents, all citing one source each."""
    app_records = [_erate_app("270007901", "221768")]
    frn_records = [_erate_frn("269900001", "221768", "Fiber Co")]
    doc_records = [
        _erate_doc("270007901", "221768", chr(ord("a") + index), index + 1)
        for index in range(docs)
    ]
    sources = [
        _source(app_records, provider="socrata", capability="records.query"),
        _source(frn_records, provider="socrata", capability="records.query"),
        _source(doc_records, provider="socrata", capability="records.query"),
    ]
    rows: list[Row] = [record_row(0, app_records[0])]
    rows[0].key = "form470:270007901"
    frn_row = record_row(1, frn_records[0])
    frn_row.key = "frn:269900001"
    for name in ("application_number", "billed_entity_number", "billed_entity_name"):
        cell = rows[0].fields.get(name)
        if cell is not None:
            frn_row.fields["application." + name] = cell
    frn_row.links["application"] = Link(
        status="match",
        reason="The funded FRN and the application share a billed entity number.",
        fields=["ben", "application.billed_entity_number"],
    )
    rows.append(frn_row)
    lead = rows[0]
    for index, record in enumerate(doc_records):
        row = record_row(2, record)
        row.key = f"rfp:270007901:bid-{chr(ord('a') + index)}.pdf"
        for name in ("application_number", "billed_entity_number", "billed_entity_name"):
            cell = lead.fields.get(name)
            if cell is not None:
                row.fields["application." + name] = cell
        row.links["application"] = Link(
            status="match",
            reason="The publisher uploaded this attachment to this application.",
            fields=["application_number", "application.application_number"],
        )
        rows.append(row)
    recipe: dict[str, JsonValue] = {
        "workflow": "erate",
        "inputs": {
            "state": "TX",
            "funding_year": 2027,
            "start_date": "2026-12-08",
            "end_date": "2026-12-14",
            "page": 1,
        },
        "limit": 20,
        "fresh": True,
        "preview": False,
    }
    return _report(recipe, rows, sources), doc_records


def test_erate_answers_stay_bounded_and_generate_no_actions() -> None:
    report, _ = _erate_report(docs=12)
    page = answers(report)
    row = page.rows[0]
    # E-rate records publish no follow-up reads: the answer carries no action list.
    assert row.actions == []
    # Provenance stays compact even when the answer holds 1 application + 12 attachments.
    assert len(row.provenance) == _PROVENANCE_LIMIT
    assert row.provenance[0].record_id == "socrata:270007901"
    assert all(len(r.actions) <= _ACTION_LIMIT for r in page.rows)
