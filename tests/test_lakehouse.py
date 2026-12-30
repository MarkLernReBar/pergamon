"""Tests for DuckDB lakehouse adapters (Overture, Foursquare, Form 5500, OSHA ITA)."""

from __future__ import annotations

import zipfile
from pathlib import Path

import pytest

from pergamon.errors import ProviderNotConfigured
from pergamon.providers.lakehouse import (
    DolForm5500Adapter,
    Form5500SearchInput,
    FoursquarePlacesAdapter,
    FoursquarePlacesInput,
    OshaItaAdapter,
    OshaItaSearchInput,
    OverturePlacesAdapter,
    OverturePlacesInput,
    import_form5500,
    import_osha_ita,
    lakehouse_status,
)


def test_bbox_validation_rejects_oversized_or_inverted_boxes() -> None:
    with pytest.raises(ValueError, match="min_lon"):
        OverturePlacesInput(min_lon=-97.0, max_lon=-98.0, min_lat=30.0, max_lat=31.0)
    with pytest.raises(ValueError, match="Longitude span"):
        OverturePlacesInput(min_lon=-100.0, max_lon=-95.0, min_lat=30.0, max_lat=31.0)
    with pytest.raises(ValueError, match="Latitude span"):
        OverturePlacesInput(min_lon=-97.8, max_lon=-97.5, min_lat=28.0, max_lat=31.0)


@pytest.mark.asyncio
async def test_overture_adapter_queries_parquet_and_includes_emails(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    parquet_file = tmp_path / "overture.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            f"""
            COPY (
                SELECT
                    'ovr-1' AS id,
                    {{'primary': 'Austin HVAC Pros'}} AS names,
                    'hvac_contractor' AS basic_category,
                    {{'primary': 'hvac_contractor'}} AS taxonomy,
                    0.94 AS confidence,
                    'open' AS operating_status,
                    ['https://austinhvac.example'] AS websites,
                    ['+1-512-555-0100'] AS phones,
                    ['https://facebook.com/austinhvac'] AS socials,
                    ['owner@austinhvac.example'] AS emails,
                    [{{
                        'freeform': '100 Congress Ave',
                        'locality': 'Austin',
                        'region': 'TX',
                        'postcode': '78701',
                        'country': 'US'
                    }}] AS addresses,
                    {{'xmin': -97.7431, 'ymin': 30.2672, 'xmax': -97.7431, 'ymax': 30.2672}} AS bbox
            ) TO '{parquet_file}' (FORMAT PARQUET)
            """
        )
    finally:
        con.close()

    adapter = OverturePlacesAdapter(parquet_override=str(parquet_file))
    res = await adapter.execute(
        "places.search",
        OverturePlacesInput(
            min_lon=-97.8,
            max_lon=-97.7,
            min_lat=30.2,
            max_lat=30.3,
            category="hvac",
        ),
        request_id="test",
    )
    assert len(res.primitives) == 1
    place = res.primitives[0]
    assert place.title == "Austin HVAC Pros"
    assert place.attributes["emails"] == ["owner@austinhvac.example"]
    assert place.attributes["phones"] == ["+1-512-555-0100"]
    assert place.attributes["websites"] == ["https://austinhvac.example"]


@pytest.mark.asyncio
async def test_foursquare_adapter_queries_local_parquet(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    parquet_file = tmp_path / "fsq.parquet"
    con = duckdb.connect()
    try:
        con.execute(
            f"""
            COPY (
                SELECT
                    'fsq-1' AS fsq_place_id,
                    'Lone Star Plumbing' AS name,
                    30.27 AS latitude,
                    -97.75 AS longitude,
                    '200 Barton Springs Rd' AS address,
                    'Austin' AS locality,
                    'TX' AS region,
                    '78704' AS postcode,
                    'US' AS country,
                    '(512) 555-0199' AS tel,
                    'https://lonestar.example' AS website,
                    'hello@lonestar.example' AS email,
                    'lonestarplumb' AS instagram,
                    ['Plumber', 'Home Services'] AS fsq_category_labels
            ) TO '{parquet_file}' (FORMAT PARQUET)
            """
        )
    finally:
        con.close()

    adapter = FoursquarePlacesAdapter(parquet_override=str(parquet_file))
    res = await adapter.execute(
        "places.search",
        FoursquarePlacesInput(
            min_lon=-97.8,
            max_lon=-97.7,
            min_lat=30.2,
            max_lat=30.3,
            country="US",
            query="plumbing",
        ),
        request_id="test",
    )
    assert len(res.primitives) == 1
    assert res.primitives[0].title == "Lone Star Plumbing"
    assert res.primitives[0].attributes["phone"] == "(512) 555-0199"
    assert res.primitives[0].attributes["email"] == "hello@lonestar.example"
    assert res.primitives[0].attributes["instagram"] == "lonestarplumb"


@pytest.mark.asyncio
async def test_dol_form5500_import_and_query(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    csv_text = (
        "ACK_ID,SPONSOR_DFE_NAME,SPONS_DFE_EIN,PLAN_NAME,FORM_PLAN_YEAR_BEGIN_DATE,"
        "SPONS_DFE_MAIL_US_ADDRESS1,SPONS_DFE_MAIL_US_CITY,SPONS_DFE_MAIL_US_STATE,"
        "SPONS_DFE_MAIL_US_ZIP,SPONS_DFE_PHONE_NUM,ADMIN_NAME,SPONS_SIGNED_NAME,"
        "TOT_ACTIVE_PARTCP_CNT,TOT_PARTCP_BOY_CNT\n"
        "ACK001,ACME INDUSTRIAL CORP,123456789,ACME 401K PLAN,2025-01-01,"
        "100 CONGRESS AVE,AUSTIN,TX,78701,5125550100,JANE ADMIN,BOB SIGNER,420,485\n"
        "ACK002,SMALL SHOP LLC,987654321,SMALL SHOP 401K,2025-01-01,"
        "200 MAIN ST,DALLAS,TX,75201,2145550101,SAM ADMIN,PAT SIGNER,18,22\n"
    )
    zip_path = tmp_path / "f_5500_2025.zip"
    with zipfile.ZipFile(zip_path, "w") as zf:
        zf.writestr("f_5500_2025.csv", csv_text)

    store_dir = tmp_path / "store"
    adapter = DolForm5500Adapter(store_dir)
    with pytest.raises(ProviderNotConfigured):
        adapter.check_configuration()

    receipt = import_form5500(zip_path, store_dir)
    assert receipt["row_count"] == 2
    adapter.check_configuration()

    res = await adapter.execute(
        "plans.search",
        Form5500SearchInput(query="acme", state="TX", min_participants=100),
        request_id="test",
    )
    assert len(res.primitives) == 1
    org = res.primitives[0]
    assert org.title == "ACME INDUSTRIAL CORP"
    assert org.identifiers["ein"] == "123456789"
    assert org.attributes["active_participants"] == 420
    assert org.attributes["phone"] == "5125550100"
    assert org.attributes["admin_name"] == "JANE ADMIN"
    assert org.attributes["sponsor_signer"] == "BOB SIGNER"
    assert org.headquarters == "100 CONGRESS AVE, AUSTIN, TX, 78701"


@pytest.mark.asyncio
async def test_osha_ita_import_and_query(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    csv_path = tmp_path / "ita_2025.csv"
    csv_path.write_text(
        "id,company_name,establishment_name,street_address,city,state,zip_code,"
        "naics_code,annual_average_employees,total_hours_worked,year_filing_for\n"
        "9001,ACME MANUFACTURING,AUSTIN PLANT 1,500 INDUSTRIAL WAY,AUSTIN,TX,78745,"
        "332710,312,624000,2025\n"
    )
    store_dir = tmp_path / "store"
    receipt = import_osha_ita(csv_path, store_dir)
    assert receipt["row_count"] == 1

    adapter = OshaItaAdapter(store_dir)
    res = await adapter.execute(
        "establishments.search",
        OshaItaSearchInput(naics_prefix="3327", state="TX", min_employees=200),
        request_id="test",
    )
    assert len(res.primitives) == 1
    org = res.primitives[0]
    assert org.attributes["annual_average_employees"] == 312
    assert org.identifiers["naics"] == "332710"

    status = lakehouse_status(store_dir)
    assert status["duckdb_installed"] is True
    assert isinstance(status["local_stores"], dict)
    assert status["local_stores"]["osha-ita"]["present"] is True
