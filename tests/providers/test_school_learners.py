from __future__ import annotations

import io
import struct
import zipfile
import zlib
from collections.abc import Callable
from datetime import date
from typing import Any

import httpx
import pytest
from test_schools import DISTRICTS, Site, ask, district

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import school_learners, schools
from pergamon.providers.bulk_files import _inflate, read_zip_members

PAGE = b"<!doctype html><title>front page</title>" + b" " * 200


def _zip(**files: bytes) -> bytes:
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as packed:
        for name, content in files.items():
            packed.writestr(name, content)
    return out.getvalue()


def _federal() -> bytes:
    head = "LEA_NAME,LEAID,SCH_ENR_EL_M,SCH_ENR_EL_F,SCH_ENR_EL_X,TOT_ENR_M,TOT_ENR_F,TOT_ENR_X"
    rows = [
        "Springfield City,3900001,300,340,-10,1500,1500,-10",
        "Springfield City,3900001,40,20,-10,500,500,-10",
        "Springfield City,3900001,-9,-9,-10,200,200,-10",
        "Shy Local,3900002,-9,-9,-10,200,200,-10",
        "Bay Unified,0600001,2000,2100,-10,9000,9000,-10",
    ]
    return "\n".join([head, *rows]).encode("latin-1")


def _california() -> bytes:
    head = (
        "AcademicYear\tAggregateLevel\tCountyCode\tDistrictCode\tDistrictName\tCharter\t"
        "ReportingCategory\tTOTAL_ENR"
    )
    rows = [
        "2025-26\tT\t00\t\t\tALL\tELAS_EL\t999999",
        "2025-26\tD\t01\t10017\tBay\tALL\tELAS_EL\t4,600",
        "2025-26\tD\t01\t10017\tBay\tN\tELAS_EL\t4000",
        "2025-26\tD\t01\t10017\tBay\tALL\tTA\t20000",
        "2025-26\tD\t01\t10018\tCa\xf1on\tALL\tELAS_EL\t*",
        "2025-26\tD\t01\t10018\tCa\xf1on\tALL\tTA\t59",
    ]
    return "\r\n".join([head, *rows]).encode("cp1252")


def _illinois() -> bytes:
    texts = ["RCDTS", "Level", "# Student Enrollment", "# Student Enrollment - EL", "District"]
    texts += ["15-016-2990-25-0000", "School", "*n&lt;10", "01-009-2620-26-0000"]
    strings = "<sst>" + "".join(f"<si><t>{text}</t></si>" for text in texts) + "</sst>"

    def row(number: int, *cells: int | str) -> str:
        shown = "".join(
            f'<c r="{letter}{number}" t="s"><v>{cell}</v></c>'
            if isinstance(cell, int)
            else f'<c r="{letter}{number}"><v>{cell}</v></c>'
            for letter, cell in zip(("A", "B", "O", "AX"), cells, strict=True)
        )
        return f'<row r="{number}">{shown}<c r="AY{number}"/></row>'

    sheet = "<sheetData>" + row(1, 0, 1, 2, 3) + row(2, 5, 4, "3000", "870")
    sheet += row(3, 5, 6, "500", "100") + row(4, 8, 4, "284", 7) + "</sheetData>"
    return _zip(
        **{
            "xl/worksheets/sheet1.xml": b"<sheetData/>",
            "xl/worksheets/sheet2.xml": sheet.encode(),
            "xl/sharedStrings.xml": strings.encode(),
        }
    )


class Publishers(Site):
    """The API of the other tests, with the three publishers of newer counts beside it."""

    def __init__(self) -> None:
        super().__init__()
        self.files: dict[str, bytes] = {
            "2023-24-crdc-data.zip": _zip(
                **{"LEA/Enrollment.csv": b"x", "SCH/Enrollment.csv": _federal()}
            ),
            "cdenroll2526.txt": _california(),
            "SourceUrl=/Documents/2026-RC-Public-Data-Set.xlsx": _illinois(),
        }
        for year in (2024, schools._LEARNERS_YEAR):
            self.tables[schools.DISTRICTS.format(year=year)] += [
                district("0600001", "Bay Unified", 19000, fips=6, state_leaid="CA-0110017"),
                district("0600002", "Canyon Unified", 60, fips=6, state_leaid="CA-0110018"),
                district("1700001", "Lake SD 299", 3100, fips=17, state_leaid="IL-15-016-2990-25"),
            ]

    def __call__(self, request: httpx.Request) -> httpx.Response:
        host, url = request.url.host, str(request.url)
        if host == schools.HOST:
            return super().__call__(request)
        self.asked.append(request)
        if url.endswith("illinois-state-report-card-data.aspx"):
            links = "".join(
                f'<a href="/_layouts/Download.aspx?SourceUrl=/Documents/{name}.xlsx">x</a>'
                for name in ("24-RC-Pub-Data-Set", "2026-RC-Public-Data-Set", "2026-RC-Glossary")
            )
            return httpx.Response(200, text=links)
        found = next((file for name, file in self.files.items() if url.endswith(name)), None)
        if found is None:
            # This publisher answers with its front page to a wrong address.
            if host != school_learners.FEDERAL_HOST:
                return httpx.Response(404)
            found = PAGE
        asked = request.headers.get("range", "")
        if host == school_learners.CALIFORNIA_HOST or not asked:
            return httpx.Response(200, content=found)
        first, _, last = asked.removeprefix("bytes=").partition("-")
        start = int(first) if first else max(0, len(found) - int(last))
        end = min(int(last) + 1, len(found)) if first else len(found)
        span = f"bytes {start}-{end - 1}/{len(found)}"
        return httpx.Response(206, content=found[start:end], headers={"content-range": span})


@pytest.fixture(autouse=True)
def _day(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(school_learners, "_today", lambda: date(2026, 12, 26))


async def test_federal_count_adds_up_the_schools(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, Publishers(), state="OH", sort_by="english_learners")
    first = result.data["districts"][0]
    assert first["name"] == "Springfield City"
    assert first["english_language_learners"] == 700
    assert first["english_language_learners_year"] == "2023-24"
    # The share uses the pupils of the same schools and the same year.
    assert first["english_language_learners_percent"] == 17.5
    assert first["english_language_learners_schools_without_a_count"] == 1
    assert "English learners are from 2023-24, added up from the schools" in result.data["note"]
    assert "3 of 4 have no count" in result.data["note"]
    assert any("2023-24-crdc-data.zip" in url for url in result.source_urls)


async def test_states_with_a_newer_file_of_their_own(settings: Settings) -> None:
    result = await ask(settings, DISTRICTS, Publishers(), state="CA", min_english_learners=4500)
    row = result.data["districts"][0]
    assert (result.data["total"], row["english_language_learners"]) == (1, 4600)
    assert row["english_language_learners_year"] == "2025-26"
    assert row["english_language_learners_percent"] == 23.0
    assert row["english_language_learners_outside_charter_schools"] == 4000
    assert "2 districts without a count of them were left out" in result.data["note"]
    result = await ask(settings, DISTRICTS, Publishers(), state="IL", min_english_learners=1)
    row = result.data["districts"][0]
    assert (row["english_language_learners"], row["english_language_learners_percent"]) == (870, 29)
    assert row["english_language_learners_year"] == "2025-26"


async def test_one_district_shows_each_year(settings: Settings) -> None:
    result = await ask(settings, "districts.get", Publishers(), district_id="0600001")
    found = result.data["district"]
    assert found["english_language_learners"] == 4600
    assert [
        (one["english_language_learners"], one["english_language_learners_year"])
        for one in found["earlier_english_language_learners"]
    ] == [(4100, "2023-24")]
    result = await ask(settings, "districts.get", Publishers(), district_id="3900001")
    found = result.data["district"]
    assert found["english_language_learners"] == 700
    assert found["earlier_english_language_learners"][0]["english_language_learners"] == 600


async def test_an_older_count_stands_in_and_says_so(settings: Settings) -> None:
    site = Publishers()
    del site.files["cdenroll2526.txt"]
    result = await ask(settings, DISTRICTS, site, state="CA", min_english_learners=1)
    assert result.data["districts"][0]["english_language_learners"] == 4100
    assert "that CA publishes could not be read" in result.data["note"]
    del site.files["2023-24-crdc-data.zip"]
    result = await ask(settings, DISTRICTS, site, state="OH", min_english_learners=1)
    assert result.data["districts"][0]["english_language_learners_year"] == "2021-22"
    assert "newest federal count of English learners could not be read" in result.data["note"]


@pytest.mark.parametrize(
    ("read", "content"),
    [
        (school_learners.read_federal, b"LEAID,OTHER\n1,2\n"),
        (school_learners.read_federal, _federal().replace(b"300,340", b"300")),
        (school_learners.read_california, b"AcademicYear\tAggregateLevel\n2025-26\tD\n"),
        (school_learners.read_california, _california().replace(b"ELAS_EL", b"OTHER")),
        (lambda data: school_learners.read_illinois(data, b""), b"<row r='1'></row>"),
    ],
)
def test_a_changed_file_is_an_error(read: Callable[[bytes], Any], content: bytes) -> None:
    with pytest.raises(UpstreamError):
        read(content)


async def test_one_file_out_of_a_zip(settings: Settings) -> None:
    packed = _zip(**{"a.csv": b"first" * 40_000, "b.csv": b"second"})
    broken = bytearray(packed)
    broken[60] ^= 0xFF
    # A list that understates a file must not let it fill the memory.
    lying = packed.replace(struct.pack("<I", 200_000), struct.pack("<I", 10))
    files = {
        "/good.zip": packed,
        "/bad.zip": bytes(broken),
        "/lying.zip": lying,
        "/page.zip": PAGE,
    }
    asked: list[str] = []

    def serve(request: httpx.Request) -> httpx.Response:
        content, span = files[request.url.path], request.headers["range"].removeprefix("bytes=")
        asked.append(span)
        first, _, last = span.partition("-")
        start = int(first) if first else max(0, len(content) - int(last))
        end = min(int(last) + 1, len(content)) if first else len(content)
        mark = f"bytes {start}-{end - 1}/{len(content)}"
        return httpx.Response(206, content=content[start:end], headers={"content-range": mark})

    http = HttpGateway(settings, transport=httpx.MockTransport(serve), resolve_dns=False)

    async def read(name: str, wanted: str, most: int = 1_000_000) -> dict[str, bytes]:
        return await read_zip_members(
            http,
            settings,
            provider="example",
            url=f"https://files.example/{name}",
            allowed_hosts=("files.example",),
            wanted=lambda one: one == wanted,
            max_bytes=most,
        )

    assert await read("good.zip", "b.csv") == {"b.csv": b"second"}
    assert await read("good.zip", "a.csv") == {"a.csv": b"first" * 40_000}
    assert await read("good.zip", "none.csv") == {}
    body = zlib.compress(b"0" * 1_000_000)[2:-4]
    assert len(_inflate(body, 10)) == 11
    for name, wanted, most in (
        ("bad.zip", "a.csv", 1_000_000),
        ("lying.zip", "a.csv", 1_000),
        ("page.zip", "a.csv", 1_000_000),
        ("good.zip", "a.csv", 100),
    ):
        with pytest.raises(UpstreamError):
            await read(name, wanted, most)
    await http.close()
