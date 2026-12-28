"""Grants found by their receiver. Every organization and person here is made up."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ProviderNotConfigured, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.nonprofit_filings import NonprofitFilingsAdapter
from pergamon.providers.nonprofit_grants import _CHARITY, _FOUNDATION, TABLES, GrantSearch

SEARCH = "grants.search"
HEAD = (
    "OBJECTID ORG_EIN ORG_NAME_L1 ORG_NAME_L2 RETURN_TIME_STAMP TAX_PERIOD_END_DATE TAX_YEAR URL"
).split()
CHARITY = [
    *HEAD,
    *(
        _CHARITY + name
        for name in "NAME_L1 NAME_L2 EIN ADDR_L1 ADDR_L2 ADDR_CITY ADDR_STATE ADDR_ZIP PURPOSE "
        "AMT_CASH AMT_NONCSH IRC_SECTION".split()
    ),
]
FOUNDATION = [
    *HEAD,
    *(
        _FOUNDATION + name
        for name in "RECIP_NAME_ORG_L1 RECIP_NAME_ORG_L2 RECIP_NAME_PERS RECIP_ADDR_L1 "
        "RECIP_ADDR_L2 RECIP_ADDR_CITY RECIP_ADDR_STATE RECIP_ADDR_ZIP PURPOSE AMT "
        "RELATIONSHIP".split()
    ),
]


def line(prefix: str, number: str, giver: str, year: int, **cells: Any) -> dict[str, Any]:
    return {
        "OBJECTID": f"OID-{number}",
        "ORG_EIN": giver,
        "ORG_NAME_L1": {"110000001": "Bramblewick", "220000002": "OAK FAMILY FOUNDATION"}[giver],
        "ORG_NAME_L2": "Community Fund" if giver == "110000001" else None,
        "RETURN_TIME_STAMP": f"{year + 1}-0{number[-1]}-01T10:00:00-05:00",
        "TAX_PERIOD_END_DATE": f"{year}-12-31",
        "TAX_YEAR": str(year),
        "URL": f"https://example.org/{number}.xml",
        **{prefix + name: value for name, value in cells.items()},
    }


def gift(number: str, year: int, name: str, amount: str, **more: Any) -> dict[str, Any]:
    cells = {
        "NAME_L1": name,
        "ADDR_CITY": "Dayton",
        "ADDR_STATE": "OH",
        "ADDR_ZIP": "454171234",
        "PURPOSE": "General support",
        "AMT_CASH": amount,
        **more,
    }
    return line(_CHARITY, number, "110000001", year, **cells)


def paid(number: str, year: int, name: str | None, amount: str, **more: Any) -> dict[str, Any]:
    cells = {
        "RECIP_NAME_ORG_L1": name,
        "RECIP_ADDR_CITY": "DAYTON",
        "RECIP_ADDR_STATE": "OH",
        "PURPOSE": "AFTER-SCHOOL MEALS",
        "AMT": amount,
        **more,
    }
    return line(_FOUNDATION, number, "220000002", year, **cells)


LISTS: dict[str, tuple[list[str], list[dict[str, Any]]]] = {
    "public/efile_v3_1/SI-P02-T01-GRANTS-US-ORGS-GOVTS-2024.parquet": (
        CHARITY,
        [
            # The first return of the period was replaced by the second.
            gift("20240001", 2024, "Birch Food Bank Inc", "9000", EIN="330000003"),
            gift("20240002", 2024, "Birch Food Bank Inc", "8000", EIN="330000003", AMT_NONCSH="50"),
            gift("20240002", 2024, "Elm Museum", "70000", ADDR_CITY="Akron"),
        ],
    ),
    "public/efile_v3_1/SI-P02-T01-GRANTS-US-ORGS-GOVTS-2023.parquet": (
        CHARITY,
        [gift("20230001", 2023, "BIRCH FOODBANK", "6000", EIN="330000003")],
    ),
    "public/efile_v3_1/SI-P02-T01-GRANTS-US-ORGS-GOVTS-2022.parquet": (
        CHARITY,
        [gift("20220001", 2022, "BIRCH FOOD BANK", "5500")],
    ),
    "public/efilepf_v3_1/PF-P15-T01-SUPPLEMENTARY-INFO-GRANT-PAID-2024.parquet": (
        [*FOUNDATION, _FOUNDATION + "RECIP_STAT"],
        [
            paid("20240003", 2024, "THE BIRCH FOOD BANK", "1000", RECIP_STAT="PC"),
            paid("20240003", 2024, "Jo Doe", "400", RECIP_STAT="I"),
            paid("20240003", 2024, None, "300", RECIP_NAME_PERS="Al Roe"),
            paid("20240003", 2024, "SEE ATTACHED LIST", "99999"),
            paid("20240003", 2024, "FIR CLUB OF DAYTON", "200", RECIP_STAT="I"),
        ],
    ),
    # This year has no column for the standing of a receiver.
    "public/efilepf_v3_1/PF-P15-T01-SUPPLEMENTARY-INFO-GRANT-PAID-2023.parquet": (
        FOUNDATION,
        [
            paid("20230002", 2023, "Birch Food Bank", "700"),
            paid("20230002", 2023, "Ann Poe", "500", PURPOSE="Scholarship"),
            paid("20230002", 2023, "Cy Low", "500", PURPOSE="Employee hardship"),
            paid("20230002", 2023, "Cy Low", "500", RELATIONSHIP="Employee of the giver"),
            paid("20230002", 2023, "Rowan Pantry", "60", PURPOSE="Financial assistance"),
        ],
    ),
}


def parquet(path: Path, columns: list[str], rows: list[dict[str, Any]]) -> bytes:
    duckdb = pytest.importorskip("duckdb")
    con = duckdb.connect()
    con.execute(f"CREATE TABLE t ({', '.join(f'{name} VARCHAR' for name in columns)})")
    marks = ", ".join("?" * len(columns))
    con.executemany(f"INSERT INTO t VALUES ({marks})", [[r.get(c) for c in columns] for r in rows])
    con.execute(f"COPY t TO '{path}' (FORMAT PARQUET, COMPRESSION ZSTD)")
    con.close()
    return path.read_bytes()


def listing(prefix: str) -> str:
    if prefix == "public/efile":
        folders = ("efile_v2_3", "efile_v3_1", "efile_v10_0", "efilepf_v2_3", "efilepf_v3_1")
        inside = "".join(
            f"<CommonPrefixes><Prefix>public/{name}/</Prefix></CommonPrefixes>" for name in folders
        )
    else:
        inside = "".join(
            f"<Contents><Key>{key}</Key><LastModified>2026-10-09T12:00:00.000Z</LastModified>"
            "<Size>5</Size></Contents>"
            for key in LISTS
            if key.startswith(prefix)
        )
    return (
        '<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
        f"<IsTruncated>false</IsTruncated>{inside}</ListBucketResult>"
    )


class Bucket:
    def __init__(self, folder: Path) -> None:
        self.asked: list[str] = []
        self.files = {}
        for key, (columns, rows) in LISTS.items():
            self.files[key] = parquet(folder / "made.parquet", columns, rows)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        key = request.url.path.lstrip("/")
        if not key:
            return httpx.Response(200, text=listing(request.url.params["prefix"]))
        self.asked.append(key)
        return httpx.Response(200, content=self.files[key])


async def ask(bucket: Any, folder: Path | None, *questions: dict[str, Any]) -> list[dict[str, Any]]:
    settings = Settings(_env_file=None, lakehouse_dir=folder)
    http = HttpGateway(settings, transport=httpx.MockTransport(bucket), resolve_dns=False)
    try:
        adapter = NonprofitFilingsAdapter(settings, http)
        results = [await call_adapter(adapter, SEARCH, one) for one in questions]
    finally:
        await http.close()
    for result in results:
        assert len(result.primitives) == result.data["count"]
    return [result.data for result in results]


async def test_who_gave_to_one_receiver(tmp_path):
    bucket = Bucket(tmp_path)
    grants, givers, receivers = await ask(
        bucket,
        None,
        {"receiver": "Birch Food Bank", "state": "Ohio"},
        {"receiver": "Birch Food Bank", "group_by": "giver"},
        {"city": "dayton", "group_by": "receiver"},
    )
    assert [(row["amount"], row["tax_year"], row["giver"]) for row in grants["grants"]] == [
        (8050, 2024, "Bramblewick Community Fund"),
        (6000, 2023, "Bramblewick Community Fund"),
        (1000, 2024, "OAK FAMILY FOUNDATION"),
        (700, 2023, "OAK FAMILY FOUNDATION"),
    ]
    assert grants["amount_of_all"] == 15_750 and grants["total"] == 4
    assert grants["grants_by_tax_year"] == {"2023": 2, "2024": 2}
    first = grants["grants"][0]
    assert (first["return_id"], first["zip_code"], first["period_ended"]) == (
        "20240002",
        "45417",
        "2024-12-31",
    )
    assert first["name_match"] == "same_but_ending_or_short_form"
    assert [(row["giver_ein"], row["amount"], row["grants"]) for row in givers["givers"]] == [
        ("110000001", 14_050, 2),
        ("220000002", 1_700, 2),
    ]
    assert givers["givers"][0]["tax_years"] == [2023, 2024]
    top = receivers["receivers"][0]
    assert (top["receiver_ein"], top["givers"], top["grants"]) == ("330000003", 2, 3)
    # Only the two newest years are read, each once.
    assert len(bucket.asked) == len(set(bucket.asked)) == 4
    # Private persons and lines that name nobody stay out.
    names = {row["receiver"] for row in receivers["receivers"]}
    assert names == {"Birch Food Bank Inc", "BIRCH FOODBANK", "FIR CLUB OF DAYTON", "Rowan Pantry"}


@pytest.mark.parametrize("turned", [False, True])
async def test_one_row_for_many_grants_does_not_depend_on_the_order_of_the_file(
    tmp_path, monkeypatch, turned
):
    """Three spellings of one receiver are equally common, and two grants are equally large."""
    named = [
        gift("20240002", 2024, "Willow Shelter Inc", "500", PURPOSE=None, ADDR_CITY="Dayton"),
        gift("20240002", 2024, "WILLOW SHELTER", "500", PURPOSE="Beds", ADDR_CITY="DAYTON"),
        gift("20240002", 2024, "The Willow Shelter", "100", PURPOSE="Food", ADDR_CITY="Kettering"),
    ]
    older = [gift("20230001", 2023, "A Willow Shelter", "400", PURPOSE="Heat")]
    lists = dict(LISTS)
    for (key, (columns, _)), rows in zip(LISTS.items(), (named, older), strict=False):
        lists[key] = (columns, rows[::-1] if turned else rows)
    monkeypatch.setitem(globals(), "LISTS", lists)
    receivers, givers = await ask(
        Bucket(tmp_path),
        None,
        {"receiver": "Willow Shelter", "group_by": "receiver"},
        {"receiver": "Willow Shelter", "group_by": "giver"},
    )
    # The newest return first, then the largest grant, then the text.
    top = receivers["receivers"][0]
    assert (top["receiver"], top["city"], top["amount"]) == ("Willow Shelter Inc", "Dayton", 1100)
    # The largest grant names no purpose. The purpose of another grant would be wrong.
    (giver,) = givers["givers"]
    assert (giver["largest_grant"], giver["largest_to"]) == (500, "Willow Shelter Inc")
    assert "largest_purpose" not in giver


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"receiver_ein": "33-0000003"}, [8050, 6000]),
        ({"purpose": "after school"}, [1000, 700, 200]),
        ({"giver": "oak family", "min_amount": 500}, [1000, 700]),
        ({"giver_ein": "110000001", "max_amount": 7000}, [6000]),
        ({"giver_type": "charity", "city": "Akron"}, [70000]),
        ({"zip_code": "45417", "limit": 1, "offset": 1}, [8050]),
        ({"receiver": "birch", "tax_year": 2022, "giver_type": "charity"}, [5500]),
        ({"receiver": "nobody"}, []),
    ],
)
async def test_filters(tmp_path, options, expected):
    (data,) = await ask(Bucket(tmp_path), None, options)
    assert [row["amount"] for row in data["grants"]] == expected
    if not expected:
        assert "No grant fits" in data["note"]


async def test_lists_are_kept_in_the_lakehouse_folder(tmp_path):
    bucket, folder = Bucket(tmp_path), tmp_path / "lake"
    await ask(bucket, folder, {"state": "OH"})
    kept = sorted(path.name for path in (folder / "cache" / "grants").glob("*.parquet"))
    assert len(kept) == 4 and kept[0].startswith("grants-charity-2023-20261009")
    assert len(bucket.asked) == 4
    await ask(bucket, folder, {"state": "OH"})
    assert len(bucket.asked) == 4


async def test_a_year_that_is_not_there(tmp_path):
    with pytest.raises(InvalidOptions, match="2022 to 2024"):
        await ask(Bucket(tmp_path), None, {"state": "OH", "tax_year": 2031})


async def test_foreign_replies_are_errors(tmp_path):
    bucket = Bucket(tmp_path)
    for key in bucket.files:
        bucket.files[key] = b"<html>Sign in</html>"
    with pytest.raises(UpstreamError, match="could not be read as a table"):
        await ask(bucket, None, {"state": "OH"})
    key = next(key for key in LISTS if "PF-P15" in key and "2024" in key)
    changed = Bucket(tmp_path)
    changed.files[key] = parquet(tmp_path / "other.parquet", HEAD, [{"TAX_YEAR": "2024"}])
    with pytest.raises(UpstreamError, match="has no column"):
        await ask(changed, None, {"state": "OH"})


@pytest.mark.parametrize("reply", ["<html></html>", "not xml", "<ListBucketResult/>"])
async def test_a_file_list_that_is_none_is_an_error(monkeypatch, reply):
    monkeypatch.setitem(sys.modules, "duckdb", type(sys)("duckdb"))
    with pytest.raises(UpstreamError):
        await ask(lambda request: httpx.Response(200, text=reply), None, {"state": "OH"})


async def test_the_missing_extra_is_named_before_a_download(monkeypatch):
    monkeypatch.setitem(sys.modules, "duckdb", None)
    asked: list[httpx.Request] = []
    with pytest.raises(ProviderNotConfigured, match="lakehouse"):
        await ask(lambda request: asked.append(request), None, {"state": "OH"})
    assert asked == []


@pytest.mark.parametrize(
    "wrong",
    [{}, {"tax_year": 2024}, {"state": "Atlantis"}, {"receiver": "--"}, {"receiver_ein": "12"}],
)
def test_wrong_options_are_refused(wrong):
    with pytest.raises(ValidationError):
        GrantSearch(**wrong)


def test_both_lists_give_the_same_columns():
    assert len({tuple(table.columns) for table in TABLES}) == 1
