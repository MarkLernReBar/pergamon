from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from typing import Any

import httpx
import openpyxl
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import health_centers as module

YEAR = datetime.now(UTC).year - 1


def table(columns: dict[str, str], rows: list[dict[str, str]]) -> str:
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow([*columns.values(), ""])
    for row in rows:
        writer.writerow([*(row.get(key, "") for key in columns), ""])
    return out.getvalue()


def site(org_id: str, grant: str, org: str, name: str, **more: str) -> dict[str, str]:
    return {
        "grant": grant, "org_id": org_id, "site": name, "street": "1 Main St", "city": "Lima",
        "state": "OH", "zip": "45801-0001", "phone": "555-555-0100", "website": "www.example.org",
        "hours": "40.00", "status": "Active", "location": "Permanent", "kind": "Service Site",
        "added": "05/03/2015", "org": org, "org_city": "Lima", "org_state": "OH",
        "county": "Allen County", "file_day": "12/25/2026",
    } | more  # fmt: skip


SITES = [
    site("050001", "H80CS00001", "EXAMPLE FAMILY HEALTH, INC", "Main Clinic"),
    site("050001", "H80CS00001", "EXAMPLE FAMILY HEALTH, INC", "Mobile Van", state="XX", city=""),
    site("050001", "H80CS00001", "EXAMPLE FAMILY HEALTH, INC", "Old Clinic", status="Inactive"),
    site("05E0002", "LALCS00002", "SAMPLE CARE", "Sample Clinic", added="11/17/2026"),
    site("050003", "H80CS00003", "NEW HEALTH CENTER", "New Clinic", org_state="KY", state="KY"),
]


def report(kind: str, rows: list[dict[str, Any]], year: int = YEAR) -> bytes:
    """A workbook with the sheets and label rows of the yearly report."""
    book = openpyxl.Workbook()
    info = book.active
    info.title = "HealthCenterInfo"
    info.append(["BHCMISID", "GrantNumber", "ReportingYear", *module._INFO.values()])
    sheets: dict[str, list[str]] = {}
    for sheet, column, _ in module._NUMBERS:
        sheets.setdefault(sheet, []).append(column)
    sheets["HITInformation"] = [column for column, _ in module._RECORDS]
    labels = {column: name for _, column, name in module._NUMBERS} | dict(module._RECORDS)
    for row in rows:
        info.append(
            [row["org_id"], row["grant"], str(year), *(row.get(k, "-") for k in module._INFO)]
        )
    for name, columns in sheets.items():
        sheet = book.create_sheet(name)
        sheet.append(["GrantNumber", *columns])
        sheet.append([None, *(f"Label of {c}" for c in columns)])
        for row in rows:
            sheet.append([row["grant"], *(row.get(labels[c], "-") for c in columns)])
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


AWARDEES = [
    {
        "org_id": "050001", "grant": "H80CS00001", "name": "Example Family Health",
        "director": "A Person", "patients": "2000", "limited_english_patients": "500",
        "physicians_fte": "4.5", "interpreters_fte": "--", "staff_fte": "---",
        "health_center_grants": "1200000", "vendor": "NextGen Healthcare (not including OSIS)",
        "product": "NextGen Enterprise EHR", "switched": "Yes", "several": "No",
    }
]  # fmt: skip
ALIKES = [
    {
        "org_id": "05E0002", "grant": "LALCS00002", "patients": "9000",
        "limited_english_patients": "90", "vendor": "Other (please describe)",
        "other_vendor": "Epic (OCHIN)", "switched": "No",
    }
]  # fmt: skip


def grant(number: str, year: str, **more: str) -> dict[str, str]:
    return {
        "year": year, "grantee": "EXAMPLE FAMILY HEALTH, INC", "city": "Lima", "state": "OH",
        "code": "H80", "grant": number, "start": "2002-06-01 00:00:00", "end": "2028-05-31",
        "program": "Health Center Program (H80)", "purpose": "Primary care", "uei": "ABCDEFGHJKL1",
        "file_day": "2026-12-25 04:22:39.454", "abstract": "https://grants.hrsa.gov/example",
    } | more  # fmt: skip


GRANTS = [
    grant("H80CS00001", "2025"),
    grant("H80CS00001", "2026"),
    grant("D04RH00009", "2026", code="D04", program="Rural Outreach (D04)", end="2027-04-30"),
]
AMOUNTS = [
    {"year": "2025", "amount": "1000000.0000", "grant": "H80CS00001"},
    {"year": "2026", "amount": "700000.0000", "grant": "H80CS00001"},
    {"year": "2026", "amount": "50000.5000", "grant": "H80CS00001"},
]


@pytest.fixture
def files(monkeypatch: pytest.MonkeyPatch) -> dict[str, bytes | str]:
    monkeypatch.setattr(module, "_MIN_ROWS", 1)
    monkeypatch.setattr(module, "_MIN_ALIKES", 1)
    return {
        module._SITES: table(module._SITE_COLUMNS, SITES),
        module._ACTIVE: table(module._GRANT_COLUMNS, GRANTS),
        module._AMOUNTS: table(module._AMOUNT_COLUMNS, AMOUNTS),
        module._REPORT.format(kind="H80", year=YEAR): report("H80", AWARDEES),
        module._REPORT.format(kind="LAL", year=YEAR): report("LAL", ALIKES),
    }


@pytest.fixture
async def ask(settings, files):
    def serve(request: httpx.Request) -> httpx.Response:
        found = files.get(str(request.url))
        if found is None:
            return httpx.Response(404)
        return httpx.Response(200, content=found if isinstance(found, bytes) else found.encode())

    http = HttpGateway(settings, transport=httpx.MockTransport(serve), resolve_dns=False)
    adapter = module.build_adapters(settings, http)[0]

    async def run(capability: str, **options: object) -> Any:
        return await call_adapter(adapter, capability, options)

    yield run
    await http.close()


async def test_one_row_for_each_organization(ask) -> None:
    result = await ask("organizations.search", state="Ohio")
    sample, example = result.data["organizations"]
    assert (sample["name"], sample["kind"], sample["patients"]) == (
        "SAMPLE CARE", "look_alike", 9000,
    )  # fmt: skip
    assert sample["record_systems"] == ["Epic"]
    assert (example["clinics"], example["clinic_states"]) == (2, ["OH"])
    assert (example["patients"], example["limited_english_percent"]) == (2000, 25.0)
    assert (example["physicians_fte"], example["report_year"]) == (4.5, YEAR)
    # Two dashes hide a small count and three a confidential one. Neither is a zero.
    assert (example["interpreters_fte"], example["staff_fte"]) == (None, None)
    assert example["hidden"] == ["interpreters_fte", "staff_fte"]
    assert (example["record_systems"], example["switched_record_system"]) == (
        ["NextGen Healthcare"], True,
    )  # fmt: skip
    assert example["sites_as_of"] == "2026-12-25"
    assert result.data["clinics_in_these_organizations"] == 3
    assert "340B" in result.data["note"]


async def test_organization_filters(ask) -> None:
    async def found(**options: object) -> list[str]:
        rows = (await ask("organizations.search", **options)).data["organizations"]
        return [row["organization_id"] for row in rows]

    assert await found(record_system="nextgen") == ["050001"]
    assert await found(switched_record_system=True) == ["050001"]
    assert await found(min_limited_english_percent=20) == ["050001"]
    assert await found(min_patients=5000) == ["05E0002"]
    assert await found(kind="look_alike") == ["05E0002"]
    assert await found(query="example health") == ["050001"]
    assert await found(query="Example Hlth, Inc.") == ["050001"]
    # An organization without a yearly report is listed, and said to be untested when it matters.
    assert await found(state="KY") == ["050003"]
    tested = await ask("organizations.search", min_patients=1)
    assert "1 organizations without a yearly report" in tested.data["note"]


async def test_x4_a_report_without_the_number_is_said_to_be_untested(ask, files) -> None:
    """HRSA withholds some numbers. Such an organization is not one that does not fit."""
    hidden = {"org_id": "050003", "grant": "H80CS00003", "patients": "--", "switched": "No"}
    name = module._REPORT.format(kind="H80", year=YEAR)
    files[name] = report("H80", [*AWARDEES, hidden])
    said = "1 organizations with a report could not be tested"
    for options in (
        {"min_patients": 1}, {"max_patients": 100}, {"min_limited_english_percent": 1},
        {"record_system": "epic"},
    ):  # fmt: skip
        result = await ask("organizations.search", **options)
        assert "050003" not in [one["organization_id"] for one in result.data["organizations"]]
        assert said in result.data["note"], options
    # Another test already rules it out, or it is not in the asked state, or nothing was asked.
    for options in (
        {"min_patients": 1, "switched_record_system": True}, {"min_patients": 1, "state": "OH"},
        {},
    ):  # fmt: skip
        result = await ask("organizations.search", **options)
        assert "could not be tested" not in result.data["note"], options


async def test_x1_a_page_on_another_site_is_no_website_of_a_health_center(ask, files) -> None:
    def clinic(name: str, website: str) -> dict[str, str]:
        return site("050001", "H80CS00001", "EXAMPLE FAMILY HEALTH, INC", name, website=website)

    page = "www.facebook.com/examplehealth"
    rows = [clinic("A", "-"), clinic("B", page), clinic("C", "www.example.org")]
    files[module._SITES] = table(module._SITE_COLUMNS, rows)
    result = await ask("sites.search", state="OH")
    found = [(one["website"], one["web_page"]) for one in result.data["sites"]]
    assert found == [(None, None), (None, page), ("www.example.org", None)]
    result = await ask("organizations.search", state="OH")
    assert result.data["organizations"][0]["website"] == "www.example.org"
    assert result.primitives[0].website == "www.example.org"


async def test_x1_a_health_center_with_only_a_page_on_another_site(ask, files) -> None:
    page = "www.facebook.com/examplehealth"
    rows = [site("050001", "H80CS00001", "EXAMPLE FAMILY HEALTH, INC", "A", website=page)]
    files[module._SITES] = table(module._SITE_COLUMNS, rows)
    result = await ask("organizations.search", state="OH")
    [one] = result.data["organizations"]
    assert (one["website"], one["web_page"], one["website_text"]) == (None, page, None)
    assert result.primitives[0].website is None
    assert result.primitives[0].attributes["web_page"] == page


async def test_last_years_report_until_the_new_one_is_out(ask, files) -> None:
    for kind, rows in (("H80", AWARDEES), ("LAL", ALIKES)):
        del files[module._REPORT.format(kind=kind, year=YEAR)]
        files[module._REPORT.format(kind=kind, year=YEAR - 1)] = report(kind, rows, YEAR - 1)
    result = await ask("organizations.search", query="Example")
    assert result.data["organizations"][0]["report_year"] == YEAR - 1


async def test_sites(ask) -> None:
    result = await ask("sites.search", county="Allen", state="OH")
    assert [row["name"] for row in result.data["sites"]] == ["Main Clinic", "Sample Clinic"]
    assert (result.data["total"], result.data["organizations"]) == (2, 2)
    assert result.data["sites"][0]["hours_per_week"] == 40.0
    new = await ask("sites.search", added_since="2026-11-01")
    assert [(r["name"], r["added"]) for r in new.data["sites"]] == [("Sample Clinic", "2026-11-17")]
    with pytest.raises(InvalidOptions, match="No health center has organization_id 999"):
        await ask("sites.search", organization_id="999")


async def test_grants_with_the_money_of_each_year(ask) -> None:
    result = await ask("grants.search", recipient="Example Family")
    first, second = result.data["grants"]
    assert (first["grant_number"], first["end_date"]) == ("H80CS00001", "2028-05-31")
    assert first["amounts_by_year"] == {"2025": 1000000.0, "2026": 750000.5}
    assert (first["latest_award_year"], first["latest_amount"]) == (2026, 750000.5)
    assert (second["latest_amount"], second["amounts_by_year"]) == (None, {})
    assert "1 of these grants have no amount" in result.data["note"]
    assert result.primitives[0].amount == 750000.5
    by_code = await ask("grants.search", program="h80")
    assert [row["grant_number"] for row in by_code.data["grants"]] == ["H80CS00001"]
    soon = await ask("grants.search", ends_to="2027-12-31")
    assert [row["grant_number"] for row in soon.data["grants"]] == ["D04RH00009"]


@pytest.mark.parametrize(
    ("url", "content", "message"),
    [
        (module._SITES, "<html>Sorry</html>", "site file has no column"),
        (module._SITES, table(module._SITE_COLUMNS, []), "site file has only 0 rows"),
        (module._REPORT.format(kind="H80", year=YEAR), b"<html>", "not a readable workbook"),
        (module._REPORT.format(kind="H80", year=YEAR), report("H80", AWARDEES, YEAR - 1), "holds"),
        (
            module._REPORT.format(kind="H80", year=YEAR),
            report("H80", [AWARDEES[0] | {"patients": "many"}]),
            "in place of a number",
        ),
    ],
)
async def test_foreign_files_are_errors(ask, files, url: str, content, message: str) -> None:
    files[url] = content
    with pytest.raises(UpstreamError, match=message):
        await ask("organizations.search", state="OH")


async def test_foreign_grant_file_is_an_error(ask, files) -> None:
    files[module._AMOUNTS] = table(module._AMOUNT_COLUMNS, [{"year": "x", "grant": "H80CS00001"}])
    with pytest.raises(UpstreamError, match="not a number"):
        await ask("grants.search", state="OH")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("sites.search", {}),
        ("grants.search", {}),
        ("grants.search", {"state": "OH", "ends_from": "2027-01-01", "ends_to": "2026-01-01"}),
        ("organizations.search", {"min_patients": 9, "max_patients": 2}),
        ("organizations.search", {"state": "Ohioh"}),
    ],
)
async def test_bad_options(ask, capability: str, options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        await ask(capability, **options)


async def test_x8_sites_organizations_and_staff_are_counted_apart(ask) -> None:
    """X8 on another pair. A site can be a van or an office, and it is no bed and no doctor."""
    result = await ask("organizations.search", query="example family")
    (row,) = result.data["organizations"]
    assert row["clinics"] == 2
    assert row["clinics_by_use"] == {"Service Site": 2}
    assert row["clinics_by_location_type"] == {"Permanent": 2}
    assert "mobile vans" in result.data["note"]
    (item,) = result.primitives
    assert item.summary == f"2 active sites on 2026-12-25, 2,000 patients in {YEAR}"
    assert item.attributes["hidden"] == ["interpreters_fte", "staff_fte"]
    assert item.attributes["sites_as_of"] == "2026-12-25"
