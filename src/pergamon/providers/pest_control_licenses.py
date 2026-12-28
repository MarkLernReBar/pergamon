"""Licensed pest control and termite companies, from the lists of four states.

California posts a file in a public folder, Florida a public Power BI report, New York a table with
an API and Texas a text file. ``state_license_lists`` holds the search and the
``business-licenses`` provider offers it.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import Any, cast

from pydantic import Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.state_license_lists import (
    Facts,
    LicenseList,
    LicenseLists,
    LicenseSearch,
    Publishers,
    Read,
    Trade,
    changed,
    clean_text,
    given,
    iso_day,
    phone_number,
    split_name,
    table,
    zip5,
)

CAPABILITY = "pest_control_licenses.search"
_FL_ROWS = 30_000
_TEXAS_WORK = {"P": "Pest", "T": "Termite", "L": "Lawn and ornamental", "W": "Weed"}
_FL_REPORT = "67c51a70-e703-4cde-966f-0b1f524bda6d"  # Public. Part of the report's address.
_FL_HOST = "wabi-us-gov-virginia-api.analysis.usgovcloudapi.net"
_FL_COLUMNS = (
    ("license", "License Number"),
    ("license", "Customer"),
    ("license", "License Status"),
    ("license", "Expiration Date"),
    ("license", "Original Issue Date"),
    ("license", "County"),
    ("account", "Address 1"),
    ("account", "City"),
    ("account", "Business Address - State"),
    ("account", "Main Phone"),
    ("license", "Combined Categories.Category List"),
)
_TEXAS = "https://texasagriculture.gov/Portals/0/Reports/PIR/spcs_commercial_business.csv"
_BOX = "https://dca.app.box.com"
_BOX_FOLDER = "oss6hf8jys2bmgxqd2gdz7w4oepm2il9"


class PestControlLicenses(LicenseSearch, extra="forbid", str_strip_whitespace=True):
    """Find companies with a state license for pest control."""

    state: str | list[str] | None = Field(
        default=None,
        description="State that gave the license: CA, FL, NY or TX, by code or name, or a list. "
        "Leave it out for all four.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the office. Texas has none. Part of a name works when no city has "
        "exactly this name.",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County of the office. California, Florida and Texas give it.",
    )
    work: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="Words of the licensed work, such as termite, fumigation, lawn or structural.",
    )
    active_only: bool = Field(
        default=True,
        description="false adds licenses that are expired, closed or revoked, and those whose "
        "status the state does not say.",
    )


def _power_bi_query(model: int) -> JsonValue:
    """Ask the report for the pest control businesses, as its own table does."""

    def column(source: str, name: str) -> dict[str, Any]:
        return {"Column": {"Expression": {"SourceRef": {"Source": source}}, "Property": name}}

    kind = {"Literal": {"Value": "'Pest Control Business'"}}
    query = {
        "Version": 2,
        "From": [
            {"Name": "license", "Entity": "doacs_license", "Type": 0},
            {"Name": "account", "Entity": "account", "Type": 0},
        ],
        "Select": [
            {**column(source, name), "Name": f"{source}.{name}"} for source, name in _FL_COLUMNS
        ],
        "Where": [
            {
                "Condition": {
                    "In": {"Expressions": [column("license", "License Type")], "Values": [[kind]]}
                }
            }
        ],
    }
    binding = {
        "Primary": {"Groupings": [{"Projections": [*range(len(_FL_COLUMNS))]}]},
        "DataReduction": {"DataVolume": 3, "Primary": {"Window": {"Count": _FL_ROWS}}},
        "Version": 1,
    }
    command = {"SemanticQueryDataShapeCommand": {"Query": query, "Binding": binding}}
    return cast(
        JsonValue,
        {
            "version": "1.0.0",
            "queries": [{"Query": {"Commands": [command]}}],
            "cancelQueries": [],
            "modelId": model,
        },
    )


def power_bi_rows(reply: Any) -> list[list[Any]]:
    """Unpack the rows of a public Power BI report.

    A row leaves out what the row above has (the bits of R) and what is empty (the bits of Ø). Text
    is a number in a list of values.
    """
    try:
        found = reply["results"][0]["result"]["data"]["dsr"]["DS"][0]
        if not found["IC"]:
            raise UpstreamError("The Florida report has more rows than one reply holds")
        values = found["ValueDicts"]
        schema: list[dict[str, Any]] = []
        above: list[Any] = []
        rows = []
        for packed in found["PH"][0]["DM0"]:
            schema = packed.get("S") or schema
            cells = iter(packed.get("C") or [])
            row: list[Any] = []
            for at, column in enumerate(schema):
                if packed.get("R", 0) >> at & 1:
                    row.append(above[at])
                elif packed.get("Ø", 0) >> at & 1:
                    row.append(None)
                else:
                    cell = next(cells)
                    known = isinstance(cell, int) and "DN" in column
                    row.append(values[column["DN"]][cell] if known else cell)
            rows.append(row)
            above = row
    except (KeyError, IndexError, TypeError, StopIteration) as exc:
        raise UpstreamError("The Florida report did not send its table") from exc
    return rows


def _join_work(rows: Iterable[Facts]) -> list[Facts]:
    """One row for each license, from one row for each term or each kind of work.

    The newest term stands. Of the same term an active row stands before an ended one, and both
    before one without a status.
    """

    def term(row: Facts) -> tuple[str, int]:
        rank = {"Active": 2, "": 0}.get(str(row.get("status_stated") or ""), 1)
        return str(row.get("expiration_date") or ""), rank

    joined: dict[str, Facts] = {}
    for row in rows:
        kept = joined.setdefault(str(row["license_number"]), row)
        if term(row) > term(kept):
            joined[str(row["license_number"])] = row
        elif kept is not row and term(row) == term(kept):
            both = [
                *cast(list[str], kept.get("work") or []),
                *cast(list[str], row.get("work") or []),
            ]
            kept["work"] = cast(JsonValue, list(dict.fromkeys(both)))
    return [*joined.values()]


async def _california(ask: Publishers) -> Read:
    page = await ask.get(f"{_BOX}/s/{_BOX_FOLDER}/folder/72555272087")
    text = page.content.decode("utf-8", "replace")
    found = re.search(r"Box\.postStreamData\s*=\s*(\{.*?\});\s*</script>", text, re.S)
    try:
        shared = json.loads(found[1]) if found else {}
        files = shared["/app-api/enduserapp/shared-folder"]["items"]
        newest = max(
            (one for one in files if one["name"].startswith("StructuralPest_Data")),
            key=lambda one: one["contentUpdated"],
        )
        number = int(str(newest["typedID"]).removeprefix("f_"))
    except (KeyError, TypeError, ValueError) as exc:
        raise UpstreamError("California no longer shows its pest control file") from exc
    result = await ask.get(
        f"{_BOX}/index.php",
        "public.boxcloud.com",
        params={
            "rm": "box_download_shared_file",
            "shared_name": _BOX_FOLDER,
            "file_id": f"f_{number}",
        },
    )
    needs = ("License Type", "Indiv/Org", "Org/Last Name", "License Number", "License Status")
    rows = []
    for line in table(
        result.content.decode("cp1252", "replace"), "\t", needs, "The California pest file"
    ):
        if line["Indiv/Org"] != "O":
            continue
        company, other = split_name(line["Org/Last Name"])
        last = iso_day(line.get("Expiration Date"))
        rows.append(
            given(
                company_name=company,
                doing_business_as=other,
                license_number=line["License Number"],
                license_type=line["License Type"],
                status_stated=line["License Status"],
                issued_on=iso_day(line.get("Original Issue Date")),
                # A company does not renew here, so the file names a day in 2035 or 2099.
                expiration_date=None if (last or "") > "2034" else last,
                address=" ".join(
                    filter(None, (line.get("Address Line 1"), line.get("Address Line 2")))
                ),
                city=line.get("City"),
                county=line.get("County"),
                state=line.get("State"),
                zip_code=zip5(line.get("Zip")),
                work=[
                    re.sub(r"\s*-\s*|\s*&\s*", " and ", one)
                    for one in [line.get("Speciality Code") or ""]
                    if one
                ],
            )
        )
    stamp = newest["contentUpdated"]
    return Read(rows, datetime.fromtimestamp(stamp, UTC).date().isoformat())


async def _florida(ask: Publishers) -> Read:
    key = {"X-PowerBI-ResourceKey": _FL_REPORT}
    reply = await ask.get(
        f"https://{_FL_HOST}/public/reports/{_FL_REPORT}/modelsAndExploration",
        params={"preferReadOnlySession": "true"},
        headers=key,
    )
    try:
        model = cast(Any, reply.json())["models"][0]
        number, refreshed = int(model["id"]), str(model["LastRefreshTime"])
    except (KeyError, IndexError, TypeError, ValueError) as exc:
        raise UpstreamError("Florida no longer shows its pest control report") from exc
    reply = await ask.ask(
        f"https://{_FL_HOST}/public/reports/querydata",
        _power_bi_query(number),
        params={"synchronous": "true"},
        headers=key,
    )
    rows = []
    for cells in power_bi_rows(reply.json()):
        if len(cells) != len(_FL_COLUMNS):
            raise UpstreamError("The Florida report has other columns now")
        license_number, name, status, expires, issued, county, street, city, state = cells[:9]
        if not license_number or not name:
            continue
        place = [clean_text(line) for line in str(street or "").splitlines()]
        code = re.search(r"\b(\d{5})(?:-\d{4})?$", place[-1]) if place else None
        rows.append(
            given(
                company_name=clean_text(name),
                license_number=clean_text(license_number),
                license_type="Pest control business",
                status_stated=clean_text(status),
                issued_on=_from_milliseconds(issued),
                expiration_date=_from_milliseconds(expires),
                address=" ".join(place[:-1] if code else place),
                city=clean_text(city),
                county="Miami-Dade" if county == "Dade" else clean_text(county),
                state=clean_text(state),
                zip_code=code[1] if code else None,
                phone=phone_number(cells[9]),
                work=[one for part in str(cells[10] or "").split(",") if (one := clean_text(part))],
            )
        )
    return Read(_join_work(rows), iso_day(refreshed))


async def _new_york(ask: Publishers) -> Read:
    needs = (
        "business_agency_name registration_number city state zip_code "
        "registration_effective_date registration_expiration_date pesticide_category_desc"
    ).split()
    rows = await ask.socrata("data.ny.gov", "h8u2-6ejg", needs)
    return Read(
        _join_work(
            given(
                company_name=clean_text(row.get("business_agency_name")),
                license_number=clean_text(row.get("registration_number")),
                license_type="Pesticide business or agency registration",
                period_from=iso_day(row.get("registration_effective_date")),
                expiration_date=iso_day(row.get("registration_expiration_date")),
                city=clean_text(row.get("city")),
                state=clean_text(row.get("state")),
                zip_code=zip5(row.get("zip_code")),
                work=[clean_text(row.get("pesticide_category_desc"))],
            )
            for row in rows
            if row.get("registration_number")
        ),
        None,
    )


async def _texas(ask: Publishers) -> Read:
    result = await ask.get(_TEXAS)
    needs = ("TPCL", "CATEGORIES", "LEGAL_BUSINESS_NAME", "DBA", "COUNTY", "LICENSE_EXPIRED")
    rows = []
    for line in table(
        result.content.decode("cp1252", "replace"), ",", needs, "The Texas pest file"
    ):
        company, other = line["LEGAL_BUSINESS_NAME"], line["DBA"]
        codes = line["CATEGORIES"]
        rows.append(
            given(
                company_name=company or other,
                doing_business_as=other if company and other != company else None,
                license_number=line["TPCL"],
                license_type="Structural pest control business",
                issued_on=iso_day(line.get("LICENSE_ISSUED")),
                expiration_date=iso_day(line["LICENSE_EXPIRED"]),
                insured_until=iso_day(line.get("INSURANCE_EXPIRED")),
                county=line["COUNTY"].title(),
                work=[_TEXAS_WORK.get(code, f"Category {code}") for code in codes],
            )
        )
    return Read(_join_work(rows), changed(result))


def _from_milliseconds(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        day = iso_day(value)
        return None if day and day < "1901" else day  # 1900 stands for no date.
    if not isinstance(value, int | float):
        raise UpstreamError("The Florida report has a date in another form now")
    return (datetime(1970, 1, 1) + timedelta(milliseconds=value)).date().isoformat()


PEST_CONTROL = Trade(
    provider="business-licenses",
    name="pest control",
    rows="licenses",
    industry="Pest control",
    identifier="pest_control_license",
    lists=(
        LicenseList(
            "CA",
            "California Structural Pest Control Board",
            f"{_BOX}/s/{_BOX_FOLDER}/folder/72555272087",
            _california,
            "California lists active companies and their branch offices. A registration does not "
            "run out, so there is no last day.",
            gives_status=True,
        ),
        LicenseList(
            "FL",
            "Florida Department of Agriculture and Consumer Services",
            "https://aeslicensing.fdacs.gov/Reports/PBI---Company-License/",
            _florida,
            gives_status=True,
        ),
        LicenseList(
            "NY",
            "New York State Department of Environmental Conservation",
            "https://data.ny.gov/d/h8u2-6ejg",
            _new_york,
            "New York registers every business that applies pesticides, golf courses, farms and "
            "public bodies among them. Set work to structural for firms that treat buildings. It "
            "lists current registrations only.",
        ),
        LicenseList(
            "TX",
            "Texas Department of Agriculture",
            _TEXAS,
            _texas,
            "Texas gives the county and no city, address or phone.",
        ),
    ),
    closed={},
)


class PestControlTable:
    """``BusinessLicensesAdapter`` offers this search."""

    descriptor = CapabilityDescriptor(
        id=CAPABILITY,
        summary=(
            "Search the state lists of licensed pest control and termite firms in California, "
            "Florida, New York and Texas, with license number, status, expiration date, city and "
            "county."
        ),
        input_model=PestControlLicenses,
    )

    def __init__(self, http: HttpGateway) -> None:
        self._lists = LicenseLists(http, PEST_CONTROL)

    async def search(self, options: PestControlLicenses) -> AdapterResult:
        return await self._lists.search(options, options.work)
