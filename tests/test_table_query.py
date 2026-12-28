"""Portal filters compile to each platform's syntax and never pass raw query text through."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers.portals import (
    CatalogQuery,
    DescribeQuery,
    PortalAdapter,
    Publisher,
    RowQuery,
)
from pergamon.providers.table_query import (
    Filter,
    ckan_sql,
    odsql_where,
    row_matches,
    soql_where,
)


def _filter(column: str, op: str = "eq", value: object = None) -> Filter:
    return Filter.model_validate({"column": column, "op": op, "value": value})


def _portal(platform: str) -> Publisher:
    return Publisher.model_validate(
        {
            "base": f"https://{platform}.example.org",
            "name": "Example",
            "country": "United States",
            "platform": platform,
            "sample": "abcd-1234",
        }
    )


async def _run(settings, platform, handler, capability, options, **kwargs):
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        adapter = PortalAdapter(http, _portal(platform), **kwargs)
        return await adapter.execute(capability, options, request_id="unit")
    finally:
        await http.close()


def test_soql_quotes_text_and_compares_numbers_stored_as_text() -> None:
    where = soql_where(
        [
            _filter("owner", "contains", "O'Brien"),
            _filter("units", "gte", 10),
            _filter("issued", "gte", "2026-12-01"),
            _filter("state", "in", ["OH", "MI"]),
            _filter("closed", "is_null"),
        ]
    )
    assert where == (
        "contains(upper(`owner`),upper('O''Brien')) AND `units`::number >= 10 AND "
        "`issued` >= '2026-12-01' AND `state` in('OH','MI') AND `closed` IS NULL"
    )


def test_a_value_cannot_close_its_quotes() -> None:
    attack = "x' OR 1=1 --"
    assert soql_where([_filter("a", "eq", attack)]) == "`a` = 'x'' OR 1=1 --'"
    assert odsql_where([_filter("a", "eq", 'x" or 1=1')]) == '`a` = "x\\" or 1=1"'
    sql = ckan_sql(
        "res-1",
        [_filter('a" OR 1=1 --', "eq", attack)],
        select=None,
        order_by=None,
        descending=False,
        limit=5,
        offset=0,
    )
    assert sql == (
        'SELECT * FROM "res-1" WHERE "a"" OR 1=1 --" = \'x\'\' OR 1=1 --\' '
        'ORDER BY "_id" LIMIT 5 OFFSET 0'
    )


@pytest.mark.parametrize("column", ["a) OR (1=1", "name; drop", "a b", "count(*)"])
def test_socrata_and_ods_reject_expressions_as_columns(column: str) -> None:
    with pytest.raises(InvalidOptions):
        soql_where([_filter(column, "eq", 1)])
    with pytest.raises(InvalidOptions):
        odsql_where([_filter(column, "eq", 1)])


@pytest.mark.parametrize(
    ("op", "value"),
    [("eq", None), ("in", "OH"), ("in", []), ("is_null", 1), ("contains", 4), ("gt", [1])],
)
def test_a_filter_needs_a_value_that_fits_its_operator(op: str, value: object) -> None:
    with pytest.raises(ValidationError):
        _filter("a", op, value)


async def test_socrata_rows_filter_sort_and_count(settings) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.params.get("$select") == "count(*) as total":
            return httpx.Response(200, json=[{"total": "3436"}])
        return httpx.Response(200, json=[{"owner": "ACME LLC", "sqft": "250000"}])

    result = await _run(
        settings,
        "socrata",
        handler,
        "records.query",
        RowQuery(
            dataset_id="abcd-1234",
            filters=[_filter("sqft", "gte", 200000)],
            select=["owner", "sqft"],
            order_by="sqft",
            descending=True,
            include_total=True,
            limit=1,
        ),
        socrata_app_token="free-token",
    )
    rows, count = seen
    assert rows.url.params["$where"] == "`sqft`::number >= 200000" == count.url.params["$where"]
    assert rows.url.params["$order"] == "`sqft`::number DESC NULL LAST,:id"
    assert rows.url.params["$select"] == "`owner`,`sqft`"
    assert rows.headers["x-app-token"] == "free-token"
    assert "free-token" not in str(rows.url)
    assert result.data["total"] == 3436
    assert result.page and result.page.next_cursor == "1"
    assert len(result.source_urls) == 2


async def test_opendatasoft_rows_use_odsql(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.params["where"] == (
            'search("cafe") and `date` >= date\'2026-01-01\' and startswith(`ville`,"Par")'
        )
        assert request.url.params["order_by"] == "`date` desc"
        return httpx.Response(200, json={"total_count": 1, "results": [{"ville": "Paris"}]})

    result = await _run(
        settings,
        "opendatasoft",
        handler,
        "records.query",
        RowQuery(
            dataset_id="licences",
            search="cafe",
            filters=[_filter("date", "gte", "2026-01-01"), _filter("ville", "starts_with", "Par")],
            order_by="date",
            descending=True,
        ),
    )
    assert result.data["total"] == 1


def _ckan(sql_status: int = 200, size: int = 7):
    def handler(request: httpx.Request) -> httpx.Response:
        action = request.url.path.rsplit("/", 1)[-1]
        params = request.url.params
        if action == "package_show":
            tables = [
                {"id": "r1", "name": "2025", "datastore_active": True},
                {"id": "r2", "name": "2026", "datastore_active": True},
                {"id": "pdf", "datastore_active": False},
            ]
            return httpx.Response(
                200, json={"success": True, "result": {"title": "Permits", "resources": tables}}
            )
        if action == "datastore_search_sql":
            if sql_status == 200:
                return httpx.Response(
                    200, json={"success": True, "result": {"records": [{"cost": 5}]}}
                )
            return httpx.Response(sql_status, json="Bad request - Action name not known")
        if params.get("filters"):
            assert json.loads(params["filters"]) == {"City": ["Reno"]}
        offset, limit = int(params["offset"]) if "offset" in params else 0, int(params["limit"])
        records = [
            {"City": "Reno", "cost": str(i)} for i in range(offset, min(size, offset + limit))
        ]
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {
                    "total": size,
                    "fields": [
                        {"id": "_id", "type": "int"},
                        {"id": "City", "type": "text"},
                        {"id": "cost", "type": "text"},
                    ],
                    "records": records,
                },
            },
        )

    return handler


async def test_ckan_exact_filters_use_the_simple_search(settings) -> None:
    result = await _run(
        settings,
        "ckan",
        _ckan(),
        "records.query",
        RowQuery(dataset_id="permits", resource_id="r2", filters=[_filter("City", "eq", "Reno")]),
    )
    assert result.data["resource_id"] == "r2"
    assert result.data["total"] == 7


async def test_ckan_range_filters_use_sql_when_it_is_on(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("cost", "gt", 3)])
    result = await _run(settings, "ckan", _ckan(), "records.query", query)
    assert result.data["records"] == [{"cost": 5}] and "scan" not in result.data


async def test_ckan_reads_and_filters_rows_when_sql_is_off(settings) -> None:
    query = RowQuery(
        dataset_id="permits",
        filters=[_filter("cost", "gte", 9), _filter("City", "eq", "Reno")],
        select=["cost"],
        order_by="cost",
        descending=True,
        limit=2,
    )
    result = await _run(settings, "ckan", _ckan(400, size=12), "records.query", query)
    # As text, 9 would sort above 11.
    assert result.data["records"] == [{"cost": "11"}, {"cost": "10"}]
    assert result.data["total"] == 3
    assert result.data["scan"]["complete"] is True


async def test_a_misspelled_column_is_an_error_and_not_an_empty_answer(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("costt", "gt", 1)])
    with pytest.raises(InvalidOptions, match="No such column: costt"):
        await _run(settings, "ckan", _ckan(400), "records.query", query)


async def test_a_partial_read_never_claims_a_total(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("cost", "gte", 0)], limit=1)
    result = await _run(settings, "ckan", _ckan(403, size=60_001), "records.query", query)
    assert result.data["scan"]["rows_read"] == 50_000
    assert result.data["scan"]["complete"] is False
    assert "total" not in result.data
    assert "rows can be missing" in result.data["scan"]["note"]


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("eq", 5, True),
        ("eq", "5", True),
        ("ne", 5, False),
        ("in", [4, 5], True),
        ("gt", 10, False),
        ("lt", 10, True),
        ("contains", "5", True),
        ("starts_with", "6", False),
        ("not_null", None, True),
    ],
)
def test_rows_in_memory_follow_the_same_rules(op, value, expected) -> None:
    assert row_matches({"a": "5"}, [_filter("a", op, value)]) is expected
    assert row_matches({}, [_filter("a", op, value)]) is False


async def test_ckan_rejects_a_table_from_another_dataset(settings) -> None:
    with pytest.raises(InvalidOptions, match="no queryable rows"):
        await _run(
            settings,
            "ckan",
            _ckan(),
            "records.query",
            RowQuery(dataset_id="permits", resource_id="elsewhere"),
        )


async def test_describe_lists_columns_and_every_ckan_table(settings) -> None:
    result = await _run(
        settings, "ckan", _ckan(), "datasets.describe", DescribeQuery(dataset_id="permits")
    )
    assert result.data["columns"] == [
        {"id": "City", "type": "text"},
        {"id": "cost", "type": "text"},
    ]
    assert result.data["row_count"] == 7
    assert [t["resource_id"] for t in result.data["tables"]] == ["r1", "r2"]


async def test_describe_reads_socrata_types_and_dates(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if "/resource/" in request.url.path:
            return httpx.Response(200, json=[{"total": "12"}])
        return httpx.Response(
            200,
            json={
                "name": "Permits",
                "rowsUpdatedAt": 1798000000,
                "columns": [
                    {"fieldName": "cost", "name": "Job value", "dataTypeName": "text"},
                ],
            },
        )

    result = await _run(
        settings, "socrata", handler, "datasets.describe", DescribeQuery(dataset_id="abcd-1234")
    )
    assert result.data["columns"] == [{"id": "cost", "type": "text", "label": "Job value"}]
    assert (result.data["row_count"], result.data["updated"]) == (12, "2026-12-23")


async def test_errors_carry_the_publishers_reason_and_the_free_token(settings) -> None:
    def bad_column(_: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"message": "No such column: citty"})

    def throttled(_: httpx.Request) -> httpx.Response:
        return httpx.Response(429, json={"message": "Too many requests"})

    query = RowQuery(dataset_id="abcd-1234", filters=[_filter("citty", "eq", "Reno")])
    with pytest.raises(UpstreamRejected, match="No such column: citty"):
        await _run(settings, "socrata", bad_column, "records.query", query)
    with pytest.raises(UpstreamRateLimited, match="PERGAMON_SOCRATA_APP_TOKEN"):
        await _run(settings, "socrata", throttled, "records.query", query)


async def test_socrata_falls_back_to_version_3_when_the_older_address_refuses(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(429, json={"message": "Too many requests"})
        assert request.url.path == "/api/v3/views/abcd-1234/query.json"
        assert json.loads(request.content)["query"] == (
            "SELECT * WHERE `state` = 'OH' ORDER BY :id LIMIT 5"
        )
        return httpx.Response(200, json=[{"state": "OH"}])

    query = RowQuery(dataset_id="abcd-1234", filters=[_filter("state", "eq", "OH")])
    result = await _run(
        settings, "socrata", handler, "records.query", query, socrata_app_token="free-token"
    )
    assert result.data["records"] == [{"state": "OH"}]


async def test_a_count_without_rows_is_an_error(settings) -> None:
    def reply(total: int):
        return lambda _: httpx.Response(200, json={"total_count": total, "results": []})

    query = RowQuery(dataset_id="licences")
    empty = await _run(settings, "opendatasoft", reply(0), "records.query", query)
    assert empty.data["records"] == [] and empty.data["total"] == 0
    with pytest.raises(UpstreamError, match="not evidence"):
        await _run(settings, "opendatasoft", reply(4), "records.query", query)


def _without(*keys: str, size: int = 7):
    """A CKAN portal that turned SQL off and leaves these keys out of its row pages."""
    whole = _ckan(400, size=size)

    def handler(request: httpx.Request) -> httpx.Response:
        reply = whole(request)
        if not request.url.path.endswith("/datastore_search"):
            return reply
        body = reply.json()
        for key in keys:
            del body["result"][key]
        return httpx.Response(200, json=body)

    return handler


async def test_a_table_without_a_total_is_read_to_its_end(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("cost", "gte", 40_000)])
    portal = _without("total", size=40_002)
    result = await _run(settings, "ckan", portal, "records.query", query)
    assert len(result.data["records"]) == 2
    assert result.data["scan"]["complete"] is True
    assert result.data["scan"]["rows_in_table"] == 40_002


async def test_columns_are_checked_without_a_field_list(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("costt", "gt", 1)])
    with pytest.raises(InvalidOptions, match="No such column: costt"):
        await _run(settings, "ckan", _without("fields"), "records.query", query)


@pytest.mark.parametrize("platform", ["socrata", "opendatasoft"])
async def test_a_dataset_page_without_columns_is_an_error(settings, platform) -> None:
    body: dict[str, object] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        rows = "/resource/" in request.url.path
        return httpx.Response(200, json=[{"total": "12"}] if rows else body)

    query = DescribeQuery(dataset_id="abcd-1234")
    for sent in ({}, {"status": "ok"}, {"name": "Permits"}):
        body = sent
        with pytest.raises(UpstreamError):
            await _run(settings, platform, handler, "datasets.describe", query)
    body = {"name": "Permits", "columns": [], "fields": []}
    result = await _run(settings, platform, handler, "datasets.describe", query)
    assert result.data["columns"] == []


async def test_a_dataset_search_with_a_count_and_no_rows_is_an_error(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"results": [], "resultSetSize": total})

    for total in (0, 3):
        call = _run(settings, "socrata", handler, "datasets.search", CatalogQuery(query="permits"))
        if total:
            with pytest.raises(UpstreamError, match="sent none"):
                await call
        else:
            assert (await call).data["datasets"] == []


# ------------------------------------------------------- Rows counted by their values


async def test_socrata_counts_rows_by_value(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["$select"] == (
            "`contractor`,count(*) as row_count,sum(`cost`::number) as sum_cost"
        )
        assert params["$group"] == "`contractor`"
        assert params["$having"] == "row_count >= 2"
        assert params["$order"] == "`row_count` DESC NULL LAST,`contractor`"
        assert params["$where"] == "`state` = 'OH'"
        rows = [{"contractor": "ACME", "row_count": "9", "sum_cost": "12.50"}, {"row_count": "2"}]
        return httpx.Response(200, json=rows)

    query = RowQuery(
        dataset_id="abcd-1234",
        filters=[_filter("state", "eq", "OH")],
        group_by=["contractor"],
        sum_columns=["cost"],
        min_count=2,
        limit=2,
    )
    result = await _run(settings, "socrata", handler, "records.query", query)
    assert result.data["records"] == [
        {"contractor": "ACME", "row_count": 9, "sum_cost": 12.5},
        {"contractor": None, "row_count": 2, "sum_cost": None},
    ]
    assert result.page and result.page.next_cursor is None
    assert result.primitives[0].title == "ACME: 9 rows"

    def ungrouped(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"contractor": "ACME"}])

    with pytest.raises(UpstreamError, match="without a count"):
        await _run(settings, "socrata", ungrouped, "records.query", query)


async def test_socrata_reads_numbered_columns_together(settings) -> None:
    columns = ["contact_1_name", "contact_1_type", "contact_2_name", "contact_2_type", "other_3"]
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        if "/api/views/" in request.url.path:
            return httpx.Response(200, json={"columns": [{"fieldName": c} for c in columns]})
        asked.append(params["$where"])
        if "$group" not in params:
            return httpx.Response(200, json=[{"permit": "7"}])
        name = params["$group"].strip("`")
        rows = {
            "contact_1_name": [{"contact_1_name": "ACME", "row_count": "3"}, {"row_count": "50"}],
            "contact_2_name": [{"contact_2_name": "ACME", "row_count": "4"}],
        }
        return httpx.Response(200, json=rows[name])

    filters = [_filter("contact_#_type", "eq", "BUILDER"), _filter("year", "eq", 2026)]
    query = RowQuery(dataset_id="abcd-1234", filters=filters, group_by=["contact_#_name"])
    result = await _run(settings, "socrata", handler, "records.query", query)
    assert result.data["records"] == [{"contact_#_name": "ACME", "row_count": 7}]
    assert result.data["groups"] == 1
    assert "`contact_1_type` = 'BUILDER'" in asked[0] and "`contact_2_type`" in asked[1]

    asked.clear()
    query = RowQuery(dataset_id="abcd-1234", filters=filters)
    result = await _run(settings, "socrata", handler, "records.query", query)
    assert result.data["records"] == [{"permit": "7"}]
    assert asked[0].endswith("((`contact_1_type` = 'BUILDER') OR (`contact_2_type` = 'BUILDER'))")
    query = RowQuery(dataset_id="abcd-1234", filters=[_filter("agent_#", "eq", "A")])
    with pytest.raises(InvalidOptions, match="No number fits"):
        await _run(settings, "socrata", handler, "records.query", query)
    with pytest.raises(InvalidOptions, match="Socrata portals only"):
        await _run(settings, "opendatasoft", handler, "records.query", query)


async def test_opendatasoft_counts_rows_by_value(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        assert params["select"] == "count(*) as row_count"
        assert params["group_by"] == "`ville`"
        assert params["order_by"] == "`row_count` desc"
        rows = [
            {"ville": name, "row_count": n} for name, n in (("Paris", 9), ("Lyon", 5), ("X", 1))
        ]
        return httpx.Response(200, json={"results": rows})

    query = RowQuery(dataset_id="licences", group_by=["ville"], min_count=2, limit=1)
    result = await _run(settings, "opendatasoft", handler, "records.query", query)
    assert result.data["records"] == [{"ville": "Paris", "row_count": 9}]
    assert result.page and result.page.next_cursor == "1"


@pytest.mark.parametrize("status", [200, 400])
async def test_ckan_counts_rows_by_value_with_and_without_sql(settings, status) -> None:
    portal = _ckan(status, size=12)

    def handler(request: httpx.Request) -> httpx.Response:
        if status == 200 and request.url.path.endswith("_sql"):
            assert request.url.params["sql"] == (
                'SELECT "City",count(*) AS row_count,sum("cost"::numeric) AS "sum_cost" FROM "r1" '
                'GROUP BY "City" ORDER BY "row_count" DESC NULLS LAST,"City" LIMIT 6 OFFSET 0'
            )
            rows = [{"City": "Reno", "row_count": 12, "sum_cost": "66"}]
            return httpx.Response(200, json={"success": True, "result": {"records": rows}})
        return portal(request)

    query = RowQuery(dataset_id="permits", group_by=["City"], sum_columns=["cost"])
    result = await _run(settings, "ckan", handler, "records.query", query)
    assert result.data["records"] == [{"City": "Reno", "row_count": 12, "sum_cost": 66}]
    assert ("scan" in result.data) is (status == 400)


def test_group_options_are_checked() -> None:
    for bad in (
        {"sum_columns": ["cost"]},
        {"min_count": 2},
        {"group_by": ["city"], "select": ["city"]},
        {"group_by": ["city"], "order_by": "cost"},
    ):
        with pytest.raises(ValidationError):
            RowQuery(dataset_id="permits", **bad)
