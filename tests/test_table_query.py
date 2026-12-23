"""Portal filters compile to each platform's syntax and never pass raw query text through."""

from __future__ import annotations

import json

import httpx
import pytest
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, UpstreamRateLimited, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.portals import DescribeQuery, PortalAdapter, Publisher, RowQuery
from pergamon.providers.table_query import Filter, ckan_sql, odsql_where, soql_where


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
        'SELECT * FROM "res-1" WHERE "a"" OR 1=1 --" = \'x\'\' OR 1=1 --\' LIMIT 5 OFFSET 0'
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
    assert rows.url.params["$order"] == "`sqft`::number DESC NULL LAST"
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


def _ckan(sql_status: int = 200):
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
            body = {"success": sql_status == 200, "result": {"records": [{"cost": 5}]}}
            if sql_status != 200:
                body = {"success": False, "error": {"message": "Action not available"}}
            return httpx.Response(sql_status, json=body)
        if params.get("filters"):
            assert json.loads(params["filters"]) == {"City": ["Reno"]}
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {
                    "total": 7,
                    "fields": [{"id": "_id", "type": "int"}, {"id": "City", "type": "text"}],
                    "records": [{"City": "Reno"}] if params["limit"] != "0" else [],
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


async def test_ckan_says_which_filters_work_when_sql_is_off(settings) -> None:
    query = RowQuery(dataset_id="permits", filters=[_filter("cost", "gt", 3)])
    assert (await _run(settings, "ckan", _ckan(), "records.query", query)).data["count"] == 1
    with pytest.raises(UpstreamRejected, match="Use eq or in filters"):
        await _run(settings, "ckan", _ckan(403), "records.query", query)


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
    assert result.data["columns"] == [{"id": "City", "type": "text"}]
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
