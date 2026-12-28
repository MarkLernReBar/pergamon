"""The Chicago dated prospect sources: initial licenses and moves via TableRun."""

from __future__ import annotations

import csv
import io
import os
import re
from collections.abc import Callable
from datetime import date

import httpx
import pytest

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.local import Local
from pergamon.prospect_signals import (
    _CATEGORY_FIELDS,
    _NAME_FIELDS,
    MODE_MOVES,
    MODE_NEW_LICENSES,
    OWNER_CALLS,
    RECORD_COLUMNS,
    calls,
    owners_call,
    rows,
)
from pergamon.questions import Coverage
from pergamon.research import Research
from pergamon.run import TableRun
from pergamon.tables import finish_table
from pergamon.workflow_models import WorkflowReport, parse_workflow_request

RECIPE = {
    "workflow": "prospect",
    "inputs": {
        "query": "perfume don group",
        "location": "Chicago, IL",
        "mode": MODE_NEW_LICENSES,
        "start_date": "2026-12-14",
        "end_date": "2026-12-14",
    },
}
INPUTS = {
    "query": "perfume don group",
    "start_date": date(2026, 12, 14),
    "end_date": date(2026, 12, 14),
    "mode": MODE_NEW_LICENSES,
    "limit": 2,
}

# Recorded from data.cityofchicago.org on 2026-12-16 (business records only): the
# initial licenses (application_type ISSUE, status AAI) issued 2026-12-14 whose legal
# or doing-business-as name contains "perfume don group".
LICENSES = [
    {
        "license_id": "3114114",
        "account_number": "491226",
        "site_number": "1",
        "legal_name": "PERFUME DON GROUP LLC",
        "doing_business_as_name": "PERFUME OUTLET",
        "address": "4952 W DIVERSEY AVE 1ST",
        "city": "CHICAGO",
        "state": "IL",
        "zip_code": "60639",
        "license_description": "Limited Business License",
        "business_activity": "Retail Sales of General Merchandise",
        "license_number": "3114114",
        "application_type": "ISSUE",
        "date_issued": "2026-12-14T00:00:00.000",
        "license_start_date": "2026-12-14T00:00:00.000",
        "expiration_date": "2028-11-15T00:00:00.000",
        "license_status": "AAI",
    },
    {
        "license_id": "3114093",
        "account_number": "533448",
        "site_number": "1",
        "legal_name": "JADE LIMANNI CONSULTING LLC",
        "doing_business_as_name": "JADE LIMANNI CONSULTING",
        "address": "1930 W EDDY ST  2",
        "city": "CHICAGO",
        "state": "IL",
        "zip_code": "60657",
        "license_description": "Regulated Business License",
        "business_activity": "Professional Consulting (Home Based Business)",
        "license_number": "3114093",
        "application_type": "ISSUE",
        "date_issued": "2026-12-14T00:00:00.000",
        "license_start_date": "2026-12-14T00:00:00.000",
        "expiration_date": "2028-12-15T00:00:00.000",
        "license_status": "AAI",
    },
]

# The owner dataset lists people. Checked-in fixtures use invented names only.
OWNERS = [
    {
        "account_number": "491226",
        "doing_business_as_name": "PERFUME DON GROUP LLC",
        "owner_name": None,
        "owner_first_name": "CASEY",
        "owner_middle_initial": "M",
        "owner_last_name": "ELLIS",
        "owner_name_suffix": None,
        "owner_title": "MANAGING MEMBER",
        "contact_name": "CASEY M ELLIS",
        ":id": "row-owner-1",
    },
    {
        "account_number": "491226",
        "doing_business_as_name": "PERFUME DON GROUP LLC",
        "owner_name": None,
        "owner_first_name": "RILEY",
        "owner_middle_initial": None,
        "owner_last_name": "QUINN",
        "owner_name_suffix": None,
        "owner_title": None,
        "contact_name": "RILEY QUINN",
        ":id": "row-owner-2",
    },
]


def _long_owners(count: int) -> list[dict[str, object]]:
    """Invented owners for one account, exercising the bounded owner window."""
    return [
        {
            "account_number": "491226",
            "doing_business_as_name": "PERFUME DON GROUP LLC",
            "owner_name": None,
            "owner_first_name": "TEST",
            "owner_middle_initial": None,
            "owner_last_name": f"OWNER{number}",
            "owner_name_suffix": None,
            "owner_title": "MEMBER",
            "contact_name": f"TEST OWNER{number}",
            ":id": f"row-owner-{number}",
        }
        for number in range(count)
    ]


def chicago_handler(
    licenses: list[dict[str, object]],
    owners: list[dict[str, object]],
    count: str = "2",
    owner_status: int = 200,
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "data.cityofchicago.org"
        params = request.url.params
        select = str(params["$select"])
        if request.url.path.endswith("/ezma-pppn.json"):
            if owner_status != 200:
                return httpx.Response(owner_status)
            where = str(params["$where"])
            [listed] = re.findall(r"account_number in \(([^)]*)\)", where)
            accounts = {value.strip("'") for value in listed.split(",")}
            lines = [row for row in owners if str(row["account_number"]) in accounts]
            offset = int(str(params.get("$offset", 0)))
            return httpx.Response(200, json=lines[offset : offset + int(str(params["$limit"]))])
        if select.startswith("count("):
            return httpx.Response(200, json=[{"events": count, "businesses": count}])
        offset = int(str(params.get("$offset", 0)))
        return httpx.Response(200, json=licenses[offset : offset + int(str(params["$limit"]))])

    return handler


def make_run(
    settings: Settings,
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    plan: list | None = None,
    limit: int = 2,
    max_calls: int | None = None,
) -> TableRun[WorkflowReport]:
    app = create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    service = Research(app.state.registry, app.state.gateway, settings.timeout_for)
    report = WorkflowReport(
        status="empty",
        guidance="",
        calls=plan or calls(**{**INPUTS, "limit": limit}),
        recipe=parse_workflow_request(RECIPE),
        coverage=Coverage(scope="Chicago dated license events", possible_providers=["socrata"]),
    )
    return TableRun(service, report, "test", max_calls=max_calls or 2 + OWNER_CALLS, fresh=False)


async def run_table(
    run: TableRun[WorkflowReport], *, limit: int = 2, plan: list | None = None
) -> list:
    groups = await run.read_many(plan or run.report.calls, limit, columns=RECORD_COLUMNS)
    result = await rows(run, groups)
    run.conclude(result)
    return result


def test_calls_builds_the_starting_query_and_count_offline():
    plan = calls(**INPUTS)
    [page, count] = plan
    assert page.provider == "socrata" and page.capability == "records.query"
    assert page.options["site"] == "chicago"
    assert page.options["dataset_id"] == "r5kz-chrr"
    assert page.options["limit"] == 2 and page.options["offset"] == 0
    assert page.options["order"] == "date_issued DESC,license_id DESC"
    where = str(page.options["where"])
    assert "application_type='ISSUE'" in where
    assert "license_status='AAI'" in where
    assert "date_issued >= '2026-12-14T00:00:00.000'" in where
    assert "date_issued < '2026-12-15T00:00:00.000'" in where
    for field in (*_NAME_FIELDS, *_CATEGORY_FIELDS):
        assert f"lower(coalesce({field},'')) like" in where
    assert "owner" not in str(page.options["select"])
    assert "contact" not in str(page.options["select"])
    assert str(count.options["select"]).startswith("count(*) as events")
    assert "count(distinct account_number) as businesses" in str(count.options["select"])
    assert count.options["where"] == where


def test_calls_matches_moves_by_published_change_of_location_type():
    moves = calls(
        query="tax services",
        start_date=date(2026, 12, 14),
        end_date=date(2026, 12, 14),
        mode=MODE_MOVES,
        limit=3,
    )
    assert "application_type='C_LOC'" in str(moves[0].options["where"])


def test_calls_escapes_soql_quotes_in_the_query():
    plan = calls(
        query="o'brien",
        start_date=date(2026, 12, 14),
        end_date=date(2026, 12, 14),
        mode=MODE_NEW_LICENSES,
        limit=3,
    )
    where = str(plan[0].options["where"])
    assert "like '%o''brien%'" in where
    assert str(plan[1].options["where"]) == where


@pytest.mark.parametrize(
    "kwargs",
    [
        {**INPUTS, "mode": "company"},
        {**INPUTS, "mode": "market"},
        {**INPUTS, "mode": ""},
        {**INPUTS, "start_date": date(2026, 12, 15), "end_date": date(2026, 12, 14)},
        {**INPUTS, "limit": 0},
        {**INPUTS, "limit": 21},
    ],
)
def test_calls_rejects_inputs_outside_the_published_contract(kwargs):
    with pytest.raises(ValueError):
        calls(**kwargs)


async def test_rows_publishes_one_row_per_license_event_with_listed_owners(settings):
    run = make_run(settings, chicago_handler(LICENSES, OWNERS))
    result = await run_table(run)
    report = finish_table(run.report, run.report.recipe.query_hash(), None)
    assert report.status == "partial" and report.coverage.total == 2
    assert [row.key for row in result] == [
        "chicago-license:3114114",
        "chicago-license:3114093",
    ]
    first = result[0]
    assert first.fields["title"].value == "PERFUME OUTLET"
    assert first.fields["title"].path == "facts.doing_business_as_name"
    assert first.fields["legal_name"].value == "PERFUME DON GROUP LLC"
    assert first.fields["address"].value == "4952 W DIVERSEY AVE 1ST"
    assert first.fields["event_date"].value == "2026-12-14T00:00:00.000"
    assert first.fields["event_date"].path == "facts.date_issued"
    assert first.fields["license_description"].value == "Limited Business License"
    assert first.fields["license_number"].value == "3114114"
    assert first.fields["account_number"].value == "491226"
    assert first.fields["application_type"].value == "ISSUE"
    assert first.fields["license_status"].value == "AAI"
    assert first.fields["contact.1.name"].value == "CASEY M ELLIS"
    assert first.fields["contact.1.roles"].value == "MANAGING MEMBER"
    assert first.fields["contact.1.name"].source == 2
    assert first.links["contact.1.listing"].status == "match"
    assert first.fields["contact.1.account_number"].source == 2
    assert first.fields["contact.1.account_number"].value == first.fields["account_number"].value
    assert first.fields["contact.2.name"].value == "RILEY QUINN"
    assert "contact.2.roles" not in first.fields
    assert not first.gaps
    second = result[1]
    assert second.fields["title"].value == "JADE LIMANNI CONSULTING"
    assert second.gaps["owners"] == (
        "The owners dataset lists no readable owner name for this account."
    )
    step = report.coverage.investigations["owners"]
    assert step.considered == 2 and step.checked == 2 and step.verified == 1
    owners_source = report.sources[2]
    assert owners_source.call.options["dataset_id"] == "ezma-pppn"
    assert "'491226'" in str(owners_source.call.options["where"])
    assert "'533448'" in str(owners_source.call.options["where"])
    assert any("ezma-pppn" in url for url in owners_source.provenance.source_urls)


async def test_rows_dedups_a_repeated_owner_list(settings):
    run = make_run(settings, chicago_handler(LICENSES, OWNERS + [dict(OWNERS[0])]))
    result = await run_table(run)
    report = finish_table(run.report, run.report.recipe.query_hash(), None)
    first = result[0]
    assert first.fields["contact.1.name"].value == "CASEY M ELLIS"
    assert first.fields["contact.2.name"].value == "RILEY QUINN"
    assert "contact.3.name" not in first.fields
    assert "The publisher listed the same owner more than once." in report.coverage.limitations


async def test_issue_start_and_retrieval_dates_stay_apart(settings):
    """X2 lineage: each date keeps its own field, and none of them stands in for another."""
    line = {
        **LICENSES[0],
        "date_issued": "2026-11-03T00:00:00.000",
        "license_start_date": "2026-11-16T00:00:00.000",
    }
    run = make_run(settings, chicago_handler([line], OWNERS), limit=1)
    [row] = await run_table(run, limit=1)
    assert row.fields["event_date"].path == "facts.date_issued"
    assert str(row.fields["event_date"].value).startswith("2026-11-03")
    assert str(row.fields["license_start_date"].value).startswith("2026-11-16")
    source = run.report.sources[row.fields["event_date"].source]
    fetched = source.provenance.fetched_at.isoformat()
    assert not any(str(cell.value).startswith(fetched[:10]) for cell in row.fields.values())
    # A person comes from the owner list, which is another source than the license.
    assert row.fields["contact.1.name"].source != row.fields["event_date"].source


async def test_rows_count_one_owner_once_when_the_city_holds_two_rows(settings):
    """X2: a copied row with its own ID is no second person. A son with a suffix is one."""
    owners = [
        OWNERS[0],
        {**OWNERS[0], ":id": "row-owner-3"},
        {**OWNERS[0], "owner_name_suffix": "JR", ":id": "row-owner-4"},
        {**OWNERS[0], "owner_title": "PRESIDENT", ":id": "row-owner-5"},
    ]
    for order in (owners, owners[::-1]):
        run = make_run(settings, chicago_handler(LICENSES, order))
        first = (await run_table(run))[0]
        assert sum(key.endswith(".name") for key in first.fields) == 3
    assert "coalesce(' ' || owner_name_suffix,'')" in str(owners_call(["1"]).options["select"])


async def test_rows_preserves_failures_when_the_owner_lookup_fails(settings):
    run = make_run(settings, chicago_handler(LICENSES, OWNERS, owner_status=500))
    result = await run_table(run)
    report = finish_table(run.report, run.report.recipe.query_hash(), None)
    assert report.status == "partial"
    assert all(
        row.gaps["owners"] == "Could not check this license's listed owners." for row in result
    )
    step = report.coverage.investigations["owners"]
    assert step.checked == 0
    assert step.unchecked_keys == ["chicago-license:3114093", "chicago-license:3114114"]


async def test_rows_notes_a_missing_count_instead_of_a_false_zero(settings):
    empty = make_run(settings, chicago_handler([], OWNERS, count="0"))
    result = await run_table(empty)
    assert result == [] and empty.report.coverage.total == 0
    assert empty.report.status == "empty"
    assert not any("count lookup failed" in note for note in empty.report.coverage.limitations)

    base = chicago_handler([], OWNERS)

    def broken_count(request: httpx.Request) -> httpx.Response:
        if str(request.url.params["$select"]).startswith("count("):
            return httpx.Response(500)
        return base(request)

    failed = make_run(settings, broken_count)
    result = await run_table(failed)
    assert result == []
    assert any("count lookup failed" in note for note in failed.report.coverage.limitations)
    assert failed.report.status == "failed"


async def test_rows_states_the_window_when_the_publisher_counts_more_than_the_page(settings):
    run = make_run(settings, chicago_handler([], OWNERS, count="30"))
    result = await run_table(run)
    assert result == [] and run.report.coverage.total == 30
    assert any(
        "counts 30 matching events, but this page returned none" in note
        for note in run.report.coverage.limitations
    )
    assert run.report.status == "empty"


async def test_rows_marks_the_owner_window_when_it_stops_at_the_row_budget(settings):
    run = make_run(settings, chicago_handler(LICENSES[:1], _long_owners(101)), limit=1)
    result = await run_table(run, limit=1)
    report = finish_table(run.report, run.report.recipe.query_hash(), None)
    assert report.status == "partial"
    first = result[0]
    assert first.fields["contact.100.name"].value == "TEST OWNER99"
    assert first.gaps["owners"] == "Could not check this license's listed owners."
    assert any("Could not read every listed owner" in note for note in report.coverage.limitations)
    step = report.coverage.investigations["owners"]
    assert step.checked == 0 and step.unchecked_keys == ["chicago-license:3114114"]
    # The starting page, its count and five owner pages of 20 rows each.
    assert len(report.sources) == 2 + 5


async def test_rows_excludes_owner_records_from_other_accounts(settings):
    stray = {**OWNERS[0], "account_number": "999999", ":id": "row-owner-stray"}
    run = make_run(settings, chicago_handler(LICENSES, OWNERS + [stray]))
    result = await run_table(run)
    report = finish_table(run.report, run.report.recipe.query_hash(), None)
    first = result[0]
    assert first.fields["contact.1.name"].value == "CASEY M ELLIS"
    assert first.fields["contact.2.name"].value == "RILEY QUINN"
    assert "contact.3.name" not in first.fields
    assert not report.coverage.limitations


async def test_rows_dedups_license_events_across_publisher_pages(settings):
    repeated = LICENSES + [dict(LICENSES[0])]
    run = make_run(settings, chicago_handler(repeated, OWNERS))
    result = await run_table(run)
    assert [row.key for row in result] == [
        "chicago-license:3114114",
        "chicago-license:3114093",
    ]
    assert not any(
        "two rows for one license ID" in note for note in run.report.coverage.limitations
    )


def test_owners_call_batches_account_numbers_and_escapes_them():
    call = owners_call(["491226", "533'448"])
    where = str(call.options["where"])
    assert where == "account_number in ('491226','533''448')"
    assert call.options["order"] == "account_number,:id"


@pytest.mark.skipif(os.getenv("PERGAMON_LIVE_CHICAGO") != "1", reason="Opt-in Chicago reads")
async def test_live_chicago_portal_samples_both_event_modes():
    app = create_app(Settings(env="development", default_cache_ttl_seconds=0))
    async with app.router.lifespan_context(app):
        service = Research(app.state.registry, app.state.gateway, app.state.settings.timeout_for)

        def build() -> TableRun[WorkflowReport]:
            report = WorkflowReport(
                status="empty",
                guidance="",
                calls=[],
                recipe=parse_workflow_request(RECIPE),
                coverage=Coverage(
                    scope="Chicago dated license events", possible_providers=["socrata"]
                ),
            )
            return TableRun(service, report, "live", max_calls=2 + OWNER_CALLS, fresh=True)

        # Initial licenses: the recorded working example from 2026-12-14.
        run = build()
        plan = calls(
            query="perfume don group",
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 14),
            mode=MODE_NEW_LICENSES,
            limit=2,
        )
        groups = await run.read_many(plan, 2, columns=RECORD_COLUMNS)
        result = await rows(run, groups)
        run.conclude(result)
        assert run.report.status in ("complete", "partial")
        assert run.report.coverage.total is not None and run.report.coverage.total >= 1
        assert len(result) >= 1
        for row in result:
            assert row.key.startswith("chicago-license:")
            assert row.fields["application_type"].value == "ISSUE"
            assert str(row.fields["event_date"].value).startswith("2026-12-14")
        moves_run = build()
        moves_plan = calls(
            query="tax services",
            start_date=date(2026, 12, 14),
            end_date=date(2026, 12, 14),
            mode=MODE_MOVES,
            limit=2,
        )
        moves_groups = await moves_run.read_many(moves_plan, 2, columns=RECORD_COLUMNS)
        moves_result = await rows(moves_run, moves_groups)
        moves_run.conclude(moves_result)
        assert moves_run.report.status in ("complete", "partial")
        assert len(moves_result) >= 1
        for row in moves_result:
            assert row.fields["application_type"].value == "C_LOC"
            assert str(row.fields["event_date"].value).startswith("2026-12-14")
        assert "owners" in moves_run.report.coverage.investigations


def test_agent_can_continue_to_the_counted_last_license_and_preview_its_directory_lookup(
    settings, tmp_path
):
    handler = chicago_handler(LICENSES, OWNERS)
    with Local(
        settings=settings, transport=httpx.MockTransport(handler), resolve_dns=False
    ) as client:
        first = client.agent(
            {
                "query": "workflow prospect",
                "inputs": RECIPE["inputs"],
                "preview": False,
                "limit": 1,
            }
        )
        assert first.status == "partial" and first.next_search
        assert first.result.rows[0].facts["event_date"] == LICENSES[0]["date_issued"]
        follow = first.result.rows[0].directory_preview
        preview = client.agent(follow.model_dump(exclude={"topic"}))
        assert preview.status == "preview" and not preview.preview.sources
        assert preview.preview.recipe.inputs.query == LICENSES[0]["doing_business_as_name"]
        second = client.agent(first.next_search)
        assert second.publisher_pages == 2 and not second.next_search
        assert second.result.prospect_totals.rows == 2
        assert len({r.key for r in second.result.rows}) == 2
        assert second.result.prospect_totals.with_named_people > 0
        report = client.agent(
            {"topic": "session", "query": second.session, "inputs": {"part": "report"}}
        ).report
        assert report.coverage.total == 2
        for row in report.rows:
            if "contact.1.name" in row.fields:
                source = report.sources[row.fields["contact.1.name"].source]
                assert source.call.options["dataset_id"] == "ezma-pppn"
        path = tmp_path / "events.csv"
        path.write_text(client.agent(second.export).csv)
        batch = client.prospects(path)
        assert batch.status == "preview"
        assert batch.rows[0].site.address == LICENSES[0]["address"]
        assert batch.rows[0].name == LICENSES[0]["doing_business_as_name"]
        assert batch.rows[0].location == "CHICAGO, IL"
        preview_rows = list(csv.DictReader(io.StringIO(batch.csv())))
        assert preview_rows[0]["input_id"] == "chicago-license:3114114"
        assert preview_rows[1]["input_account_number"] == LICENSES[1]["account_number"]


def test_compact_table_groups_by_account_without_repeating_citations(settings):
    """A month of Chicago licenses must fit in one chat reply."""
    count = 60
    licenses = [
        {**LICENSES[0], "license_id": str(4000000 + i), "account_number": str(600000 + i // 2)}
        for i in range(count)
    ]
    with Local(
        settings=settings,
        transport=httpx.MockTransport(chicago_handler(licenses, OWNERS, count=str(count))),
        resolve_dns=False,
    ) as client:
        reply = client.agent(
            {
                "query": "workflow prospect",
                "inputs": RECIPE["inputs"],
                "preview": False,
                "limit": 20,
                "max_pages": 3,
            }
        )
        full = client.agent(reply.export).csv
        compact = client.agent(reply.table).csv
    rows = list(csv.DictReader(io.StringIO(compact)))
    cited = list(csv.DictReader(io.StringIO(full)))
    assert [row["row_key"] for row in rows] == [row["row_key"] for row in cited]
    assert len(rows) == count and len({row["account_number"] for row in rows}) == count // 2
    assert "field_sources" not in rows[0] and "field_sources" in cited[0]
    for row, original in zip(rows, cited, strict=True):
        assert row["account_number"] == original["account_number"]
        assert row["source_url"].startswith("https://data.cityofchicago.org/")
        assert row["read_at"]
    assert len(compact) * 5 < len(full)


def test_compact_table_keeps_cells_spreadsheet_safe(settings):
    risky = {**LICENSES[0], "doing_business_as_name": "=HYPERLINK(1)"}
    with Local(
        settings=settings,
        transport=httpx.MockTransport(chicago_handler([risky], OWNERS)),
        resolve_dns=False,
    ) as client:
        reply = client.agent(
            {"query": "workflow prospect", "inputs": RECIPE["inputs"], "preview": False}
        )
        [row] = csv.DictReader(io.StringIO(client.agent(reply.table).csv))
    assert row["title"] == "'=HYPERLINK(1)"
