"""The 340B list. Every hospital, clinic and person here is made up."""

from __future__ import annotations

import io
import json
import zipfile
from pathlib import Path

import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ProviderNotConfigured, ResourceNotFound
from pergamon.providers import drug_discounts as dd


def entity(number: str, name: str, **more) -> dict:
    return {
        "id340B": number, "ceId": 1, "entityType": "DSH", "name": name, "participating": "TRUE",
        "participatingStartDate": "2015-04-01T00:00:00",
        "streetAddress": {"addressLine1": "1 Main St", "city": "Dayton", "state": "OH",
                          "zip": "45402"},
        "billingAddress": {}, "shippingAddresses": [], "medicaidNumbers": [],
        "npiNumbers": [{"npiNumber": "1000000001", "state": "OH"}],
        "authorizingOfficial": {"name": "Made Up Person", "phoneNumber": "5550100"},
        "primaryContact": {"name": "Made Up Person", "phoneNumber": "5550100"},
        "contractPharmacies": [], "editDate": "2026-12-01T10:00:00.1", **more,
    }  # fmt: skip


def pharmacy(name: str, begin: str = "2020-01-01T00:00:00", end: str | None = None) -> dict:
    row = {"name": name, "beginDate": begin, "address": {"city": "Dayton", "state": "OH"}}
    return row | ({"terminationDate": end} if end else {})


ENTITIES = [
    entity(
        "DSH1", "St. Acme's Hospital", cmsCertificationNumber="360999",
        contractPharmacies=[pharmacy("Corner Drug"),
                            pharmacy("Old Drug", end="2021-01-01T00:00:00"),
                            pharmacy("Next Drug", begin="2999-01-01T00:00:00")],
    ),
    entity("DSH1A", "St. Acme's Hospital", subName="Acme Eye {Clinic}", parentId340B="DSH1",
           cmsCertificationNumber="360999"),
    entity("CH2", "Acme Health Center", entityType="CH", participating="FALSE",
           terminationDate="2024-01-01T00:00:00", terminationReason="Site closure"),
    entity("CH3", "Beta Health Center", entityType="CH", participating="FALSE",
           participatingStartDate="2999-01-01T00:00:00"),
]  # fmt: skip


def export(path: Path, rows: list[dict] = ENTITIES) -> Path:
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("LIST.JSON", json.dumps({"coveredEntities": rows}))
    return path


@pytest.fixture
def adapter(settings, tmp_path) -> dd.DrugDiscountAdapter:
    pytest.importorskip("duckdb")
    receipt = dd.import_hrsa_340b(export(tmp_path / "list.zip"), tmp_path)
    assert receipt["row_count"] == 4
    assert b"Made Up Person" not in (tmp_path / dd.HRSA_340B_PARQUET).read_bytes()
    return dd.DrugDiscountAdapter(settings.model_copy(update={"lakehouse_dir": tmp_path}))


async def test_search_finds_who_is_in_the_program_today(adapter) -> None:
    result = await call_adapter(adapter, "entities.search", {"name": "st acmes hosp"})
    assert [row["id_340b"] for row in result.data["entities"]] == ["DSH1", "DSH1A"]
    row = result.data["entities"][0]
    assert (row["status"], row["started"], row["group"]) == ("in_program", "2015-04-01", "hospital")
    assert (row["other_sites_in_program"], row["contract_pharmacies"]) == (1, 1)
    assert result.data["list_date"] == "2026-12-01"
    assert "Made Up Person" not in result.model_dump_json()


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"state": "OH", "status": "any"}, ["CH2", "CH3", "DSH1", "DSH1A"]),
        ({"state": "OH", "status": "ended"}, ["CH2"]),
        ({"state": "OH", "status": "starts_later"}, ["CH3"]),
        ({"medicare_number": "360999", "main_sites_only": True}, ["DSH1"]),
        ({"npi": "1000000001", "group": "hospital"}, ["DSH1", "DSH1A"]),
        ({"npi": "1999999999"}, []),
        ({"name": "cme"}, []),
        ({"city": "dayton", "zip_code": "45402", "group": "tb"}, []),
    ],
)
async def test_filters(adapter, options, expected) -> None:
    result = await call_adapter(adapter, "entities.search", options)
    assert sorted(row["id_340b"] for row in result.data["entities"]) == expected
    assert result.data["total"] == len(expected)


async def test_get_lists_only_active_pharmacies(adapter) -> None:
    result = await call_adapter(adapter, "entities.get", {"id_340b": "dsh1"})
    assert [p["name"] for p in result.data["pharmacies"]] == ["Corner Drug"]
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "entities.get", {"id_340b": "NONE"})


async def test_a_missing_file_says_how_to_get_it(settings) -> None:
    adapter = dd.DrugDiscountAdapter(settings.model_copy(update={"lakehouse_dir": None}))
    with pytest.raises(ProviderNotConfigured, match="Covered Entity Daily Export"):
        await call_adapter(adapter, "entities.search", {"state": "OH"})


def test_rows_are_read_in_small_pieces(monkeypatch) -> None:
    monkeypatch.setattr(dd, "_CHUNK", 64)
    text = json.dumps({"coveredEntities": ENTITIES}, indent=1)
    assert list(dd._records(io.StringIO(text))) == ENTITIES


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ('{"other": []}', "Not the HRSA"),
        (json.dumps({"coveredEntities": ENTITIES})[:-40], "cut off"),
        ('{"coveredEntities": [1]}', "not an object"),
    ],
)
def test_a_foreign_file_is_an_error(text, message) -> None:
    with pytest.raises(ValueError, match=message):
        list(dd._records(io.StringIO(text)))


def test_a_changed_row_is_an_error() -> None:
    row = entity("X", "Acme")
    with pytest.raises(ValueError, match="participating"):
        dd._row(row | {"participating": "yes"}, "2026-12-26")
    del row["npiNumbers"]
    with pytest.raises(ValueError, match="npiNumbers"):
        dd._row(row, "2026-12-26")


@pytest.mark.parametrize("options", [{}, {"group": "hospital"}, {"name": "."}, {"npi": "12"}])
def test_bad_options_stop_before_the_search(options) -> None:
    with pytest.raises(ValidationError):
        dd.EntitySearch.model_validate(options)


@pytest.mark.parametrize(
    ("typed", "match"),
    [
        ("Saint Acme's Hosp.", "same_but_ending_or_short_form"),
        ("St Acmes Hospital, Inc", "same_but_ending_or_short_form"),
        ("St. Acme", "holds_the_words"),
    ],
)
async def test_short_forms_and_punctuation_do_not_matter(adapter, typed: str, match: str) -> None:
    data = (await call_adapter(adapter, "entities.search", {"name": typed})).data
    assert [row["id_340b"] for row in data["entities"]] == ["DSH1", "DSH1A"]
    assert data["entities"][0]["name_match"] == match
    assert "candidate" in data["note"]
