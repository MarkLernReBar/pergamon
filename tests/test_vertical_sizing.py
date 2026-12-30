"""Tests for general-purpose vertical sizing providers and custom lakehouse tables."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.base import EmptyOptions
from pergamon.providers.lakehouse import (
    LakehouseQueryInput,
    LakehouseTableAdapter,
    register_table,
)
from pergamon.providers.vertical_sizing import (
    OsmOverpassAdapter,
    OsmSizingInput,
    PageExtractAdapter,
    PageExtractInput,
)


def test_osm_bbox_rejects_oversized_boxes() -> None:
    with pytest.raises(ValueError, match="Longitude span"):
        OsmSizingInput(min_lon=-99.0, max_lon=-97.0, min_lat=30.0, max_lat=30.5)


@pytest.mark.asyncio
async def test_osm_overpass_extracts_hotel_rooms_and_fails_over_on_502() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.host)
        if request.url.host == "overpass.openstreetmap.fr":
            return httpx.Response(502, text="busy")
        return httpx.Response(
            200,
            json={
                "elements": [
                    {
                        "type": "way",
                        "id": 123456,
                        "center": {"lat": 30.265, "lon": -97.743},
                        "tags": {
                            "name": "The Driskill",
                            "tourism": "hotel",
                            "rooms": "189",
                            "stars": "4",
                            "brand": "Unbound Collection",
                            "website": "https://driskillhotel.com",
                            "addr:housenumber": "604",
                            "addr:street": "Brazos St",
                            "addr:city": "Austin",
                            "addr:state": "TX",
                        },
                    }
                ]
            },
        )

    http = HttpGateway(Settings(), transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        adapter = OsmOverpassAdapter(http)
        res = await adapter.execute(
            "places.sizing",
            OsmSizingInput(
                min_lon=-97.76,
                max_lon=-97.72,
                min_lat=30.25,
                max_lat=30.29,
                tag_key="tourism",
                tag_value="hotel",
                require_tag="rooms",
            ),
            request_id="test",
        )
        assert "overpass.openstreetmap.fr" in calls and calls[-1] == "overpass-api.de"
        assert len(res.primitives) == 1
        place = res.primitives[0]
        assert place.title == "The Driskill"
        sizing = place.attributes["sizing"]
        assert isinstance(sizing, dict)
        assert sizing["rooms"] == 189
        assert sizing["stars"] == 4
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_page_extract_reads_schema_org_and_vertical_sizing_claims() -> None:
    html = """
    <html>
      <head>
        <script type="application/ld+json">
          {
            "@context": "https://schema.org",
            "@type": "Hotel",
            "name": "Harbor Grand Hotel",
            "numberOfRooms": 312,
            "starRating": {"@type": "Rating", "ratingValue": "4.5"},
            "telephone": "+1-512-555-0140"
          }
        </script>
      </head>
      <body>
        <p>Harbor Grand operates 312 guest rooms, 18,500 sq ft of meeting space,
        and a fleet of 12 shuttle vans across 3 locations.</p>
      </body>
    </html>
    """

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html)

    http = HttpGateway(Settings(), transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        adapter = PageExtractAdapter(http)
        res = await adapter.execute(
            "metrics.extract",
            PageExtractInput(url="https://harborgrand.example/about"),
            request_id="test",
        )
        by_metric = {(m["metric"], m["source"]): m["value"] for m in res.data["metrics"]}  # type: ignore[index]
        assert by_metric[("rooms", "schema_org")] == 312
        assert by_metric[("rooms", "page_text")] == 312
        assert by_metric[("square_feet", "page_text")] == 18500
        assert by_metric[("fleet_vehicles", "page_text")] == 12
        assert by_metric[("locations", "page_text")] == 3
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_custom_lakehouse_table_register_and_query_hotel_rooms(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    csv_path = tmp_path / "fl_dbpr_lodging.csv"
    csv_path.write_text(
        "license_number,business_name,city,state,rental_units,license_type\n"
        "HOT1001,OCEANVIEW RESORT,MIAMI BEACH,FL,420,Hotel\n"
        "HOT1002,BISCAYNE SUITES,MIAMI,FL,185,Hotel\n"
        "HOT1003,PALM MOTEL,TAMPA,FL,32,Motel\n"
    )
    store_dir = tmp_path / "lakehouse"
    meta = register_table(
        "fl_lodging",
        csv_path,
        store_dir,
        description="Florida DBPR licensed hotels with exact room counts",
    )
    assert meta["row_count"] == 3
    assert "rental_units" in meta["columns"]  # type: ignore[operator]

    adapter = LakehouseTableAdapter(store_dir)
    listed = await adapter.execute("tables.list", EmptyOptions(), request_id="test")
    assert listed.data["count"] == 1  # type: ignore[index]

    queried = await adapter.execute(
        "rows.query",
        LakehouseQueryInput(
            table="fl_lodging",
            contains={"city": "miami"},
            min_value={"rental_units": 150},
            sort_by="rental_units",
            limit=10,
        ),
        request_id="test",
    )
    rows = queried.data["rows"]  # type: ignore[index]
    assert len(rows) == 2
    assert rows[0]["business_name"] == "OCEANVIEW RESORT"
    assert rows[0]["rental_units"] == 420
    assert rows[1]["business_name"] == "BISCAYNE SUITES"

    with pytest.raises(UpstreamError, match="Unknown column"):
        await adapter.execute(
            "rows.query",
            LakehouseQueryInput(table="fl_lodging", contains={"bogus_col": "x"}),
            request_id="test",
        )
