"""Licensed asbestos removal and pest control companies, from the lists that states post.

Each state posts its list in its own form: a table with an API, a text file, a web page or a public
Power BI report. Each list is small, so it is read whole once a day and searched here. Most lists
also hold the licenses of single workers. Those rows are left out, and so are contact persons and
e-mail addresses.
"""

from __future__ import annotations

import csv
import io
import json
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Literal, cast

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.company_names import CANDIDATE_NOTE, MATCHES, NameMatch, WantedName, name_words
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitives import Organization
from pergamon.providers.bulk_files import Memory

CAPABILITY = "trade_licenses.search"
_PROVIDER = "business-licenses"
_TIMEOUT_SECONDS = 60.0
_MOST_ROWS = 50_000
Facts = dict[str, JsonValue]
Trade = Literal["asbestos", "pest_control"]
_TRADE_NAMES: dict[Trade, str] = {"asbestos": "asbestos removal", "pest_control": "pest control"}
_STATE_NAMES = {code: name.title() for name, code in US_STATES.items()}
# Lists that were looked for and are not open. Each was checked in December 2026.
_CLOSED: dict[tuple[Trade, str], str] = {
    ("asbestos", "NY"): (
        "The New York labor department shows its list of licensed asbestos contractors only in a "
        "report that asks for a sign-in. data.ny.gov has the certificates of single workers only."
    ),
}


class TradeLicenses(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Find licensed companies of one trade."""

    trade: Trade = Field(
        description="asbestos covers CA, DE, FL, IL, VA and WA. pest_control covers CA, FL, NY and "
        "TX."
    )
    state: str | list[str] | None = Field(
        default=None,
        description="State that gave the license, or a list. Leave it out for every state read.",
    )
    company: str | None = Field(
        default=None, min_length=2, max_length=120, description="Name or trade name."
    )
    license_number: str | None = Field(default=None, min_length=1, max_length=40)
    city: str | None = Field(
        default=None, min_length=2, max_length=60, description="City of the office. Texas has none."
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County of the office. California, Florida, Illinois and Texas give it.",
    )
    work: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description="Words of the licensed work, such as termite, fumigation, lawn or structural. "
        "Only the pest control lists name it.",
    )
    status: Literal["active", "any"] = Field(
        default="active", description="active leaves out expired, closed and revoked licenses."
    )
    issued_from: date | None = Field(
        default=None, description="First licensed on or after this day. Not every state says when."
    )
    expires_to: date | None = Field(
        default=None, description="Runs out on or before this day, for renewals that are due."
    )
    limit: int = Field(default=25, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=50_000)

    @field_validator("state")
    @classmethod
    def check_state(cls, value: str | list[str] | None) -> list[str] | None:
        if value is None:
            return None
        codes = []
        for one in [value] if isinstance(value, str) else value:
            plain = " ".join(one.split()).lower()
            code = US_STATES.get(plain, plain.upper())
            if code not in _STATE_NAMES:
                raise ValueError(f"{one} is not a US state")
            codes.append(code)
        if not codes:
            raise ValueError("Name a state or leave state out")
        return list(dict.fromkeys(codes))

    @model_validator(mode="after")
    def check_name(self) -> TradeLicenses:
        if self.company and not name_words(self.company):
            raise ValueError("The company name has no letters or digits")
        return self


@dataclass(frozen=True, slots=True)
class _Read:
    rows: list[Facts]
    dated: str | None  # The day the publisher last changed the list.


@dataclass(frozen=True, slots=True)
class _List:
    trade: Trade
    state: str
    publisher: str
    page: str
    read: Callable[[_Lists], Awaitable[_Read]]
    note: str = ""


# Small helpers


def _clean(value: Any) -> str:
    text = " ".join(str(value if value is not None else "").replace("\u200b", "").split())
    return "" if text.casefold() in ("na", "n/a", "null", "-") else text


def _day(value: Any) -> str | None:
    """An ISO day from 12/31/2027, 12-31-2027 or 2027-12-31T00:00:00."""
    text = _clean(value)
    if not text:
        return None
    if found := re.match(r"(\d{4})-(\d\d)-(\d\d)", text):
        year, month, day = map(int, found.groups())
    elif found := re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text):
        month, day, year = map(int, found.groups())
    else:
        raise UpstreamError("A license list has a date in another form now")
    try:
        return date(year, month, day).isoformat()
    except ValueError as exc:
        raise UpstreamError("A license list has a date that does not exist") from exc


def _phone(value: Any) -> str:
    digits = re.sub(r"\D", "", _clean(value))
    if len(digits) == 11 and digits[0] == "1":
        digits = digits[1:]
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else ""


def _zip(value: Any) -> str:
    text = _clean(value)
    digits = re.sub(r"\D", "", text)
    if len(digits) == 4:  # A table of numbers drops the first zero.
        return f"0{digits}"
    return digits[:5] if len(digits) >= 5 else text


def _row(**facts: JsonValue) -> Facts:
    return {name: value for name, value in facts.items() if value not in (None, "", [])}


def _split_name(name: str) -> tuple[str, str]:
    """The company and its trade name from ``Oak LLC Dba Birch``."""
    whole, _, other = _clean(name).partition(" Dba ")
    if not other:
        parts = re.split(r"(?i)\s+(?:d/?b/?a)[:.]?\s+", whole, maxsplit=1)
        whole, other = parts[0], parts[1] if len(parts) > 1 else ""
    return whole.strip(" ,"), other.strip()


def _table(text: str, delimiter: str, needs: Iterable[str], source: str) -> list[dict[str, str]]:
    # Tab files are not quoted, so one stray quote in a name would swallow the lines after it.
    quoting: Literal[0, 3] = csv.QUOTE_NONE if delimiter == "\t" else csv.QUOTE_MINIMAL
    lines = csv.reader(
        io.StringIO(text), delimiter=delimiter, skipinitialspace=True, quoting=quoting
    )
    head = [name.strip().lstrip("\ufeff") for name in next(lines, [])]
    if missing := set(needs) - set(head):
        raise UpstreamError(f"{source} no longer has the column {sorted(missing)[0]}")
    return [dict(zip(head, map(_clean, line), strict=False)) for line in lines if len(line) > 1]


def _join_work(rows: Iterable[Facts]) -> list[Facts]:
    """One row for each license, from one row for each term or each kind of work.

    The newest term stands, and an active row stands before an ended one of the same term.
    """

    def term(row: Facts) -> tuple[str, bool]:
        return str(row.get("expires") or ""), row.get("status_stated") in (None, "Active")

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


def _lines(cell: Tag) -> list[str]:
    """The lines of a table cell, where <br> ends a line."""
    for end in cell.find_all("br"):
        end.replace_with("\n")
    return [line for part in cell.get_text().split("\n") if (line := _clean(part))]


# DBPR numbers the counties by name, from 11 on.
_FLORIDA = (
    "Alachua,Baker,Bay,Bradford,Brevard,Broward,Calhoun,Charlotte,Citrus,Clay,Collier,Columbia,"
    "Miami-Dade,DeSoto,Dixie,Duval,Escambia,Flagler,Franklin,Gadsden,Gilchrist,Glades,Gulf,"
    "Hamilton,Hardee,Hendry,Hernando,Highlands,Hillsborough,Holmes,Indian River,Jackson,Jefferson,"
    "Lafayette,Lake,Lee,Leon,Levy,Liberty,Madison,Manatee,Marion,Martin,Monroe,Nassau,Okaloosa,"
    "Okeechobee,Orange,Osceola,Palm Beach,Pasco,Pinellas,Polk,Putnam,St. Johns,St. Lucie,"
    "Santa Rosa,Sarasota,Seminole,Sumter,Suwannee,Taylor,Union,Volusia,Wakulla,Walton,Washington"
).split(",")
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
_FL_ROWS = 30_000
_FL_ASBESTOS = "https://www2.myfloridalicense.com/sto/file_download/extracts/lic59asb.csv"
_VIRGINIA = (
    "https://www.dpor.virginia.gov/sites/default/files/Records%20and%20Documents/Regulant%20List/"
    "3306__crnt.txt"
)
_TEXAS = "https://texasagriculture.gov/Portals/0/Reports/PIR/spcs_commercial_business.csv"
_BOX = "https://dca.app.box.com"
_BOX_FOLDER = "oss6hf8jys2bmgxqd2gdz7w4oepm2il9"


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


class _Lists:
    """One reader for each list."""

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def _get(self, url: str, *hosts: str, **more: Any) -> HttpResult:
        host = url.split("/")[2]
        result = await self._http.get(
            url, allowed_hosts=(host, *hosts), timeout_seconds=_TIMEOUT_SECONDS, **more
        )
        ensure_success(result, provider=_PROVIDER)
        return result

    async def _socrata(self, host: str, table: str, needs: Sequence[str]) -> list[dict[str, Any]]:
        result = await self._get(
            f"https://{host}/resource/{table}.json",
            params={"$select": ",".join(needs), "$order": ":id", "$limit": _MOST_ROWS},
        )
        rows = cast(Any, result.json())
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError(f"{host} did not send the expected licenses")
        if len(rows) == _MOST_ROWS:
            raise UpstreamError(f"{host} has more licenses than one read holds")
        return rows

    # Asbestos

    async def california_asbestos(self) -> _Read:
        result = await self._get("https://www.dir.ca.gov/databases/doshacru/acruList.asp")
        soup = BeautifulSoup(result.content, "html.parser")
        rows = []
        for line in soup.find_all("tr"):
            cells = line.find_all("td", recursive=False)
            if len(cells) != 7 or not cells[0].find("a", href=re.compile("regno=")):
                continue
            number, board, names, limits, place, expires, phone = map(_lines, cells)
            other = [re.sub(r"(?i)^dba:?\s*", "", name) for name in names[1:]]
            spot = re.fullmatch(r"(.*?),?\s+([A-Z]{2})", " ".join(place))
            rows.append(
                _row(
                    company=names[0],
                    doing_business_as=" ".join(other),
                    license_number=number[0],
                    contractor_license_number=" ".join(board),
                    license_type="Asbestos contractor registration",
                    limits=" ".join(limits),
                    expires=_day(" ".join(expires)),
                    city=spot[1] if spot else " ".join(place),
                    address_state=spot[2] if spot else None,
                    phone=_phone(" ".join(phone)),
                )
            )
        dated = re.search(r"(?i)updated\s+on\s+(\d+/\d+/\d{4})", soup.get_text(" "))
        return _Read(rows, _day(dated[1]) if dated else None)

    async def delaware_asbestos(self) -> _Read:
        needs = "name certno expdate address1 city state zipcode phone1 certtype".split()
        rows = await self._socrata("data.delaware.gov", "f677-ahd9", needs)
        return _Read(
            [
                _row(
                    company=_clean(row.get("name")),
                    license_number=_clean(row.get("certno")),
                    license_type=_clean(row.get("certtype")),
                    expires=_day(row.get("expdate")),
                    address=_clean(row.get("address1")),
                    city=_clean(row.get("city")),
                    address_state=_clean(row.get("state")),
                    zip_code=_zip(row.get("zipcode")),
                    phone=_phone(row.get("phone1")),
                )
                for row in rows
            ],
            None,
        )

    async def florida_asbestos(self) -> _Read:
        result = await self._get(_FL_ASBESTOS)
        lines = [
            [*map(_clean, line)]
            for line in csv.reader(io.StringIO(result.content.decode("cp1252", "replace")))
        ]
        if not lines or any(len(line) < 18 or line[0] != "59" for line in lines if line):
            raise UpstreamError("The Florida asbestos file has another form now")
        rows = []
        for line in lines:
            if not line or line[1] != "ZA":  # The other rows are consultants and other persons.
                continue
            code = int(line[11]) - 11 if line[11].isdigit() else -1
            rows.append(
                _row(
                    company=line[2],
                    license_number=line[20] if len(line) > 20 and line[20] else f"ZA{line[12]}",
                    license_type="Asbestos business",
                    status_stated="Inactive"
                    if line[14] == "I"
                    else {"C": "Current"}.get(line[13], line[13]),
                    issued=_day(line[15]),
                    expires=_day(line[17]),
                    address=" ".join(filter(None, line[5:8])),
                    city=line[8],
                    county=_FLORIDA[code] if 0 <= code < len(_FLORIDA) else None,
                    address_state=line[9],
                    zip_code=_zip(line[10]),
                )
            )
        return _Read(rows, None)

    async def illinois_asbestos(self) -> _Read:
        needs = (
            "contractor_id_numb contractor_name address city state zip county cert_expiration_date "
            "phone"
        ).split()
        rows = await self._socrata("illinois-edp.data.socrata.com", "kt5u-9dcu", needs)
        out = []
        for row in rows:
            company, other = _split_name(str(row.get("contractor_name") or ""))
            out.append(
                _row(
                    company=company,
                    doing_business_as=other,
                    license_number=_clean(row.get("contractor_id_numb")),
                    license_type="Asbestos contractor",
                    expires=_day(row.get("cert_expiration_date")),
                    address=_clean(row.get("address")),
                    city=_clean(row.get("city")),
                    county=_clean(row.get("county")),
                    address_state=_clean(row.get("state")),
                    zip_code=_zip(row.get("zip")),
                    phone=_phone(row.get("phone")),
                )
            )
        return _Read(out, None)

    async def virginia_asbestos(self) -> _Read:
        result = await self._get(_VIRGINIA)
        needs = ("CERTIFICATE #", "BUSINESS NAME", "EXPIRATION DATE", "CERTIFICATION DATE", "CITY")
        rows = []
        for line in _table(
            result.content.decode("cp1252", "replace"), "\t", needs, "The Virginia asbestos file"
        ):
            company, other = _split_name(line["BUSINESS NAME"])
            if not company:
                continue
            rows.append(
                _row(
                    company=company,
                    doing_business_as=other,
                    license_number=line["CERTIFICATE #"],
                    license_type="Asbestos contractor",
                    issued=_day(line["CERTIFICATION DATE"]),
                    expires=_day(line["EXPIRATION DATE"]),
                    address=" ".join(
                        filter(
                            None,
                            (line.get("FIRST LINE ADDRESS"), line.get("SECOND LINE ADDRESS")),
                        )
                    ),
                    city=line["CITY"],
                    address_state=line.get("STATE"),
                    zip_code=_zip(line.get("FIVE DIGIT ZIP CODE")),
                )
            )
        return _Read(rows, _changed(result))

    async def washington_asbestos(self) -> _Read:
        result = await self._get(
            "https://www.lni.wa.gov/licensing-permits/other-licenses-permits/asbestos-certification"
        )
        soup = BeautifulSoup(result.content, "html.parser")
        rows = []
        for line in soup.find_all("tr"):
            cells = line.find_all("td", recursive=False)
            if len(cells) not in (2, 3):
                continue
            first = _lines(cells[0])
            at = next((at for at, text in enumerate(first) if text.startswith("UBI")), None)
            last = " ".join(_lines(cells[-1]))
            if not at:
                continue
            spot = re.fullmatch(r"(.*?)\s*,\s*([A-Z]{2})\s*(\d{5})?.*", first[-1])
            facts = _row(
                company=" ".join(first[:at]),
                business_number=re.sub(r"\D", "", first[at]),
                license_type="Asbestos abatement contractor",
                address=" ".join(first[at + 1 : -1]),
                city=spot[1] if spot else None,
                address_state=spot[2] if spot else None,
                zip_code=spot[3] if spot else None,
            )
            if len(cells) == 2:
                facts |= {"status_stated": "Revoked", "revoked": _day(last)}
            else:
                found = re.fullmatch(r"(ABCN\d+)\s*(\d+/\d+/\d{4})", last)
                if not found:
                    raise UpstreamError("Washington shows its asbestos certificates in another way")
                phones = filter(None, map(_phone, _lines(cells[1])))
                facts |= _row(
                    license_number=found[1], expires=_day(found[2]), phone=next(phones, None)
                )
            rows.append(facts)
        dated = re.search(r"last updated ([A-Z][a-z]+ \d+, \d{4})", soup.get_text(" "))
        day = datetime.strptime(dated[1], "%B %d, %Y").date().isoformat() if dated else None
        return _Read(rows, day)

    # Pest control

    async def california_pest(self) -> _Read:
        page = await self._get(f"{_BOX}/s/{_BOX_FOLDER}/folder/72555272087")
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
        result = await self._get(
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
        for line in _table(
            result.content.decode("cp1252", "replace"), "\t", needs, "The California pest file"
        ):
            if line["Indiv/Org"] != "O":
                continue
            company, other = _split_name(line["Org/Last Name"])
            last = _day(line.get("Expiration Date"))
            rows.append(
                _row(
                    company=company,
                    doing_business_as=other,
                    license_number=line["License Number"],
                    license_type=line["License Type"],
                    status_stated=line["License Status"],
                    issued=_day(line.get("Original Issue Date")),
                    # A company does not renew here, so the file names a day in 2035 or 2099.
                    expires=None if (last or "") > "2034" else last,
                    address=" ".join(
                        filter(None, (line.get("Address Line 1"), line.get("Address Line 2")))
                    ),
                    city=line.get("City"),
                    county=line.get("County"),
                    address_state=line.get("State"),
                    zip_code=_zip(line.get("Zip")),
                    work=[
                        re.sub(r"\s*-\s*|\s*&\s*", " and ", one)
                        for one in [line.get("Speciality Code") or ""]
                        if one
                    ],
                )
            )
        stamp = newest["contentUpdated"]
        return _Read(rows, datetime.fromtimestamp(stamp, UTC).date().isoformat())

    async def florida_pest(self) -> _Read:
        key = {"X-PowerBI-ResourceKey": _FL_REPORT}
        reply = await self._get(
            f"https://{_FL_HOST}/public/reports/{_FL_REPORT}/modelsAndExploration",
            params={"preferReadOnlySession": "true"},
            headers=key,
        )
        try:
            model = cast(Any, reply.json())["models"][0]
            number, refreshed = int(model["id"]), str(model["LastRefreshTime"])
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            raise UpstreamError("Florida no longer shows its pest control report") from exc
        reply = await self._http.post_json(
            f"https://{_FL_HOST}/public/reports/querydata",
            allowed_hosts=(_FL_HOST,),
            params={"synchronous": "true"},
            headers=key,
            json_body=_power_bi_query(number),
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(reply, provider=_PROVIDER)
        rows = []
        for cells in power_bi_rows(reply.json()):
            if len(cells) != len(_FL_COLUMNS):
                raise UpstreamError("The Florida report has other columns now")
            license_number, name, status, expires, issued, county, street, city, state = cells[:9]
            if not license_number or not name:
                continue
            place = [_clean(line) for line in str(street or "").splitlines()]
            code = re.search(r"\b(\d{5})(?:-\d{4})?$", place[-1]) if place else None
            rows.append(
                _row(
                    company=_clean(name),
                    license_number=_clean(license_number),
                    license_type="Pest control business",
                    status_stated=_clean(status),
                    issued=_from_milliseconds(issued),
                    expires=_from_milliseconds(expires),
                    address=" ".join(place[:-1] if code else place),
                    city=_clean(city),
                    county="Miami-Dade" if county == "Dade" else _clean(county),
                    address_state=_clean(state),
                    zip_code=code[1] if code else None,
                    phone=_phone(cells[9]),
                    work=[one for part in str(cells[10] or "").split(",") if (one := _clean(part))],
                )
            )
        return _Read(_join_work(rows), _day(refreshed))

    async def new_york_pest(self) -> _Read:
        needs = (
            "business_agency_name registration_number city state zip_code "
            "registration_effective_date registration_expiration_date pesticide_category_desc"
        ).split()
        rows = await self._socrata("data.ny.gov", "h8u2-6ejg", needs)
        return _Read(
            _join_work(
                _row(
                    company=_clean(row.get("business_agency_name")),
                    license_number=_clean(row.get("registration_number")),
                    license_type="Pesticide business or agency registration",
                    period_from=_day(row.get("registration_effective_date")),
                    expires=_day(row.get("registration_expiration_date")),
                    city=_clean(row.get("city")),
                    address_state=_clean(row.get("state")),
                    zip_code=_zip(row.get("zip_code")),
                    work=[_clean(row.get("pesticide_category_desc"))],
                )
                for row in rows
                if row.get("registration_number")
            ),
            None,
        )

    async def texas_pest(self) -> _Read:
        result = await self._get(_TEXAS)
        needs = ("TPCL", "CATEGORIES", "LEGAL_BUSINESS_NAME", "DBA", "COUNTY", "LICENSE_EXPIRED")
        rows = []
        for line in _table(
            result.content.decode("cp1252", "replace"), ",", needs, "The Texas pest file"
        ):
            company, other = line["LEGAL_BUSINESS_NAME"], line["DBA"]
            codes = line["CATEGORIES"]
            rows.append(
                _row(
                    company=company or other,
                    doing_business_as=other if company and other != company else None,
                    license_number=line["TPCL"],
                    license_type="Structural pest control business",
                    issued=_day(line.get("LICENSE_ISSUED")),
                    expires=_day(line["LICENSE_EXPIRED"]),
                    insured_until=_day(line.get("INSURANCE_EXPIRED")),
                    county=line["COUNTY"].title(),
                    work=[_TEXAS_WORK.get(code, f"Category {code}") for code in codes],
                )
            )
        return _Read(_join_work(rows), _changed(result))


def _changed(result: HttpResult) -> str | None:
    try:
        stamp = datetime.strptime(result.header("last-modified") or "", "%a, %d %b %Y %H:%M:%S GMT")
    except ValueError:
        return None
    return stamp.date().isoformat()


def _from_milliseconds(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, str):
        day = _day(value)
        return None if day and day < "1901" else day  # 1900 stands for no date.
    if not isinstance(value, int | float):
        raise UpstreamError("The Florida report has a date in another form now")
    return (datetime(1970, 1, 1) + timedelta(milliseconds=value)).date().isoformat()


LISTS = (
    _List(
        "asbestos",
        "CA",
        "California Department of Industrial Relations",
        "https://www.dir.ca.gov/databases/doshacru/acruList.asp",
        _Lists.california_asbestos,
    ),
    _List(
        "asbestos",
        "DE",
        "Delaware Division of Facilities Management",
        "https://data.delaware.gov/d/f677-ahd9",
        _Lists.delaware_asbestos,
        "Delaware also lists firms that only inspect or test. license_type tells them apart.",
    ),
    _List(
        "asbestos",
        "FL",
        "Florida Department of Business and Professional Regulation",
        _FL_ASBESTOS,
        _Lists.florida_asbestos,
        "A Florida asbestos business can be a consultant or a contractor. The file does not say "
        "which.",
    ),
    _List(
        "asbestos",
        "IL",
        "Illinois Department of Public Health",
        "https://illinois-edp.data.socrata.com/d/kt5u-9dcu",
        _Lists.illinois_asbestos,
    ),
    _List(
        "asbestos",
        "VA",
        "Virginia Department of Professional and Occupational Regulation",
        _VIRGINIA,
        _Lists.virginia_asbestos,
        "Virginia lists current licenses only.",
    ),
    _List(
        "asbestos",
        "WA",
        "Washington State Department of Labor and Industries",
        "https://www.lni.wa.gov/licensing-permits/other-licenses-permits/asbestos-certification",
        _Lists.washington_asbestos,
        "Washington lists certified and revoked contractors, not those that let a certificate "
        "lapse.",
    ),
    _List(
        "pest_control",
        "CA",
        "California Structural Pest Control Board",
        f"{_BOX}/s/{_BOX_FOLDER}/folder/72555272087",
        _Lists.california_pest,
        "California lists active companies and their branch offices. A registration does not run "
        "out, so there is no last day.",
    ),
    _List(
        "pest_control",
        "FL",
        "Florida Department of Agriculture and Consumer Services",
        "https://aeslicensing.fdacs.gov/Reports/PBI---Company-License/",
        _Lists.florida_pest,
    ),
    _List(
        "pest_control",
        "NY",
        "New York State Department of Environmental Conservation",
        "https://data.ny.gov/d/h8u2-6ejg",
        _Lists.new_york_pest,
        "New York registers every business that applies pesticides, golf courses, farms and public "
        "bodies among them. Set work to structural for firms that treat buildings. It lists "
        "current registrations only.",
    ),
    _List(
        "pest_control",
        "TX",
        "Texas Department of Agriculture",
        _TEXAS,
        _Lists.texas_pest,
        "Texas gives the county and no city, address or phone.",
    ),
)


def _status(row: Facts, today: str) -> str:
    """Active, or what ended it. A license whose last day has passed is not active."""
    stated = str(row.get("status_stated") or "")
    if stated and stated.casefold() not in ("active", "current"):
        return stated
    expires = row.get("expires")
    if expires and str(expires) < today:
        return "Expired"
    return "Active" if stated or expires else "Unknown"


def _plain(text: Any) -> str:
    plain = " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).split())
    return re.sub(r"^(?:saint|ste?) ", "st ", re.sub(r" county$", "", plain))


def _fits(row: Facts, options: TradeLicenses) -> bool:
    if options.status == "active" and row["status"] != "Active":
        return False
    if options.license_number:
        same = [
            re.sub(r"[\W_]+", "", str(one)).upper().lstrip("0")
            for one in (options.license_number, row.get("license_number") or "")
        ]
        if same[0] != same[1]:
            return False
    if options.city and _plain(options.city) != _plain(row.get("city")):
        return False
    if options.county and _plain(options.county) != _plain(row.get("county")):
        return False
    if options.work:
        words = _plain(" ".join(map(str, cast(list[JsonValue], row.get("work") or []))))
        if not all(word in words for word in _plain(options.work).split()):
            return False
    if options.issued_from and str(row.get("issued") or "") < options.issued_from.isoformat():
        return False
    return not options.expires_to or (
        "" < str(row.get("expires") or "") <= options.expires_to.isoformat()
    )


class TradeLicenseTable:
    """The search over every list. ``BusinessLicensesAdapter`` offers it."""

    descriptor = CapabilityDescriptor(
        id=CAPABILITY,
        summary=(
            "Search state lists of licensed asbestos contractors and licensed pest control or "
            "termite firms, with license number, status, expiration date, city and county."
        ),
        input_model=TradeLicenses,
    )

    def __init__(self, http: HttpGateway) -> None:
        self._lists = _Lists(http)
        self._memory = Memory()

    async def _read(self, one: _List) -> _Read:
        async def build() -> _Read:
            found = await one.read(self._lists)
            if not found.rows or any(not row.get("company") for row in found.rows):
                raise UpstreamError(
                    f"{_STATE_NAMES[one.state]} did not send its {_TRADE_NAMES[one.trade]} licenses"
                )
            return found

        return await self._memory.remember(f"{one.trade}/{one.state}", build)

    async def search(self, options: TradeLicenses) -> AdapterResult:
        lists = [one for one in LISTS if one.trade == options.trade]
        have = {one.state: one for one in lists}
        states = cast(list[str], options.state) or [*have]
        missing: dict[str, str] = {}
        read: list[tuple[_List, _Read]] = []
        errors: list[PergamonError] = []
        for state in states:
            if state not in have:
                missing[state] = _CLOSED.get(
                    (options.trade, state),
                    f"No open list of {_TRADE_NAMES[options.trade]} licenses in "
                    f"{_STATE_NAMES[state]} is read here. Ask the state's licensing office.",
                )
                continue
            try:
                read.append((have[state], await self._read(have[state])))
            except PergamonError as exc:
                missing[state] = f"{_STATE_NAMES[state]} did not answer. {exc.message}"
                errors.append(exc)
        if errors and not read:
            raise errors[0]
        if not options.state and (reason := _CLOSED.get((options.trade, "NY"))):
            missing["NY"] = reason
        wanted = WantedName(options.company) if options.company else None
        today = datetime.now(UTC).date().isoformat()
        found: list[Facts] = []
        ended = 0
        anyhow = options.model_copy(update={"status": "any"})
        for one, table in read:
            for row in table.rows:
                whole: Facts = {
                    "license_state": one.state,
                    **row,
                    "status": _status(row, today),
                    "source_url": one.page,
                }
                names = [str(row[key]) for key in ("company", "doing_business_as") if key in row]
                match = wanted.match(*names) if wanted else None
                if (wanted and not match) or not _fits(whole, anyhow):
                    continue
                if not _fits(whole, options):
                    ended += 1
                    continue
                found.append(whole | ({"name_match": match} if match else {}))
        found.sort(
            key=lambda row: (
                MATCHES.index(cast(NameMatch, row["name_match"])) if wanted else 0,
                str(row["company"]).casefold(),
                str(row["license_state"]),
                str(row.get("license_number")),
            )
        )
        page = found[options.offset : options.offset + options.limit]
        end = options.offset + len(page)
        total = len(found) if read else None
        return AdapterResult(
            data={
                "trade": options.trade,
                "licenses": cast(JsonValue, page),
                "count": len(page),
                "total": total,
                "not_active_left_out": ended,
                "lists_read": {
                    one.state: _row(
                        publisher=one.publisher, updated=table.dated, rows=len(table.rows)
                    )
                    for one, table in read
                },
                "not_searched": cast(JsonValue, missing),
                "note": _note(options, read, page, ended),
            },
            primitives=[_organization(row) for row in page],
            source_urls=[one.page for one, _ in read],
            page=Page(total=total, next_cursor=str(end) if end < len(found) and page else None),
            license="State records. Each state sets its own terms",
            attribution="; ".join(one.publisher for one, _ in read) or "State licensing offices",
        )


def _note(
    options: TradeLicenses, read: Sequence[tuple[_List, _Read]], page: Sequence[Facts], ended: int
) -> str:
    if not read:
        return "No list could be searched. See not_searched, and do not read this as a no."
    parts = []
    if not page:
        parts.append("No license fits in the lists that were read.")
    if ended:
        parts.append(
            f"{ended:,} more that fit are not active. Set status to any for them."
            if options.status == "active"
            else ""
        )
    parts.append(
        "status is Active when the state calls the license active, or gives none and the last day "
        "has not passed. Licenses of single workers are left out."
    )
    for option, column, lacks in (
        ("city", "city", "gives no city"),
        ("county", "county", "gives no county"),
        ("work", "work", "does not name the kind of work"),
        ("issued_from", "issued", "does not say when a license was first given"),
    ):
        without = [
            _STATE_NAMES[one.state]
            for one, table in read
            if getattr(options, option) and not any(column in row for row in table.rows)
        ]
        parts += [f"{state} {lacks}, so none of its rows can fit." for state in without]
    parts += [one.note for one, _ in read if one.note]
    if options.company:
        parts.append(CANDIDATE_NOTE)
    return " ".join(filter(None, parts))


def _organization(row: Mapping[str, JsonValue]) -> Organization:
    number = str(row.get("license_number") or row.get("business_number") or row["company"])
    place = ", ".join(str(row[key]) for key in ("city", "address_state") if row.get(key))
    return Organization(
        id=f"{_PROVIDER}:trade:{row['license_state']}:{number}",
        provider=_PROVIDER,
        title=str(row["company"]),
        name=str(row["company"]),
        location=place or None,
        url=str(row["source_url"]),
        summary=f"{row['license_type']} {number}, {row['status']}, "
        f"{_STATE_NAMES[str(row['license_state'])]}.",
        attributes={**row},
    )
