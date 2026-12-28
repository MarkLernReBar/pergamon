"""Companies that may remove asbestos, from the license lists of six states.

California, Delaware, Florida, Illinois, Virginia and Washington post their lists without a sign-in
or a key. ``state_license_lists`` holds the search.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import datetime

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.base import SourceAdapter
from pergamon.providers.state_license_lists import (
    LicenseList,
    LicenseLists,
    LicenseSearch,
    Publishers,
    Read,
    Trade,
    cell_lines,
    changed,
    clean_text,
    given,
    iso_day,
    phone_number,
    split_name,
    table,
    zip5,
)

_PROVIDER = "asbestos-contractors"
_SEARCH = "contractors.search"
_CA_PAGE = "https://www.dir.ca.gov/databases/doshacru/acruList.asp"
_WA_PAGE = "https://www.lni.wa.gov/licensing-permits/other-licenses-permits/asbestos-certification"
_FL_FILE = "https://www2.myfloridalicense.com/sto/file_download/extracts/lic59asb.csv"
_VA_FILE = (
    "https://www.dpor.virginia.gov/sites/default/files/Records%20and%20Documents/Regulant%20List/"
    "3306__crnt.txt"
)
# DBPR numbers the counties by name, from 11 on.
_FLORIDA = (
    "Alachua,Baker,Bay,Bradford,Brevard,Broward,Calhoun,Charlotte,Citrus,Clay,Collier,Columbia,"
    "Miami-Dade,DeSoto,Dixie,Duval,Escambia,Flagler,Franklin,Gadsden,Gilchrist,Glades,Gulf,"
    "Hamilton,Hardee,Hendry,Hernando,Highlands,Hillsborough,Holmes,Indian River,Jackson,Jefferson,"
    "Lafayette,Lake,Lee,Leon,Levy,Liberty,Madison,Manatee,Marion,Martin,Monroe,Nassau,Okaloosa,"
    "Okeechobee,Orange,Osceola,Palm Beach,Pasco,Pinellas,Polk,Putnam,St. Johns,St. Lucie,"
    "Santa Rosa,Sarasota,Seminole,Sumter,Suwannee,Taylor,Union,Volusia,Wakulla,Walton,Washington"
).split(",")


class AsbestosContractorSearchInput(LicenseSearch, extra="forbid", str_strip_whitespace=True):
    """Find companies with a state license to remove asbestos."""

    state: str | list[str] | None = Field(
        default=None,
        description="State that gave the license: CA, DE, FL, IL, VA or WA, by code or name, or a "
        "list. Leave it out for all six.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="City of the office, which can be in another state. Part of a name works when "
        "no city has exactly this name.",
    )
    county: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="County of the office. Only Florida and Illinois give it.",
    )
    license_number: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        description="Registration or certificate number, a California contractor license (CSLB) "
        "or a Washington business number (UBI).",
    )
    active_only: bool = Field(
        default=False,
        description="true leaves out licenses that are expired, inactive or revoked, and those "
        "whose status the state does not say. Each row has a status either way.",
    )


async def _california(ask: Publishers) -> Read:
    result = await ask.get(_CA_PAGE)
    soup = BeautifulSoup(result.content, "html.parser")
    rows = []
    for line in soup.find_all("tr"):
        cells = line.find_all("td", recursive=False)
        if len(cells) != 7 or not cells[0].find("a", href=re.compile("regno=")):
            continue
        number, board, names, limits, place, expires, line_phone = map(cell_lines, cells)
        other = [re.sub(r"(?i)^dba:?\s*", "", name) for name in names[1:]]
        spot = re.fullmatch(r"(.*?),?\s+([A-Z]{2})", " ".join(place))
        rows.append(
            given(
                company_name=names[0] if names else None,
                doing_business_as=" ".join(other),
                license_number=" ".join(number),
                secondary_id=f"CSLB {' '.join(board)}" if board else None,
                license_type="Asbestos contractor registration",
                restrictions=" ".join(limits),
                expiration_date=iso_day(" ".join(expires)),
                city=spot[1] if spot else " ".join(place),
                state=spot[2] if spot else None,
                phone=phone_number(" ".join(line_phone)),
            )
        )
    dated = re.search(r"(?i)updated\s+on\s+(\d+/\d+/\d{4})", soup.get_text(" "))
    return Read(rows, iso_day(dated[1]) if dated else None)


async def _delaware(ask: Publishers) -> Read:
    needs = "name certno expdate address1 city state zipcode phone1 certtype".split()
    rows = await ask.socrata("data.delaware.gov", "f677-ahd9", needs)
    return Read(
        [
            given(
                company_name=clean_text(row.get("name")),
                license_number=clean_text(row.get("certno")),
                license_type=clean_text(row.get("certtype")),
                expiration_date=iso_day(row.get("expdate")),
                address=clean_text(row.get("address1")),
                city=clean_text(row.get("city")),
                state=clean_text(row.get("state")),
                zip_code=zip5(row.get("zipcode")),
                phone=phone_number(row.get("phone1")),
            )
            for row in rows
        ],
        None,
    )


async def _florida(ask: Publishers) -> Read:
    result = await ask.get(_FL_FILE)
    lines = [
        [*map(clean_text, line)]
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
            given(
                company_name=line[2],
                license_number=line[20] if len(line) > 20 and line[20] else f"ZA{line[12]}",
                license_type="Asbestos business",
                status_stated="Inactive"
                if line[14] == "I"
                else {"C": "Current"}.get(line[13], line[13]),
                issued_on=iso_day(line[15]),
                expiration_date=iso_day(line[17]),
                address=" ".join(filter(None, line[5:8])),
                city=line[8],
                county=_FLORIDA[code] if 0 <= code < len(_FLORIDA) else None,
                state=line[9],
                zip_code=zip5(line[10]),
            )
        )
    return Read(rows, None)


async def _illinois(ask: Publishers) -> Read:
    needs = (
        "contractor_id_numb contractor_name address city state zip county cert_expiration_date "
        "phone"
    ).split()
    rows = await ask.socrata("illinois-edp.data.socrata.com", "kt5u-9dcu", needs)
    out = []
    for row in rows:
        company, other = split_name(str(row.get("contractor_name") or ""))
        out.append(
            given(
                company_name=company,
                doing_business_as=other,
                license_number=clean_text(row.get("contractor_id_numb")),
                license_type="Asbestos contractor",
                expiration_date=iso_day(row.get("cert_expiration_date")),
                address=clean_text(row.get("address")),
                city=clean_text(row.get("city")),
                county=clean_text(row.get("county")),
                state=clean_text(row.get("state")),
                zip_code=zip5(row.get("zip")),
                phone=phone_number(row.get("phone")),
            )
        )
    return Read(out, None)


async def _virginia(ask: Publishers) -> Read:
    result = await ask.get(_VA_FILE)
    needs = ("CERTIFICATE #", "BUSINESS NAME", "EXPIRATION DATE", "CERTIFICATION DATE", "CITY")
    rows = []
    for line in table(
        result.content.decode("cp1252", "replace"), "\t", needs, "The Virginia asbestos file"
    ):
        company, other = split_name(line["BUSINESS NAME"])
        if not company:
            continue
        rows.append(
            given(
                company_name=company,
                doing_business_as=other,
                license_number=line["CERTIFICATE #"],
                license_type="Asbestos contractor",
                issued_on=iso_day(line["CERTIFICATION DATE"]),
                expiration_date=iso_day(line["EXPIRATION DATE"]),
                address=" ".join(
                    filter(
                        None,
                        (line.get("FIRST LINE ADDRESS"), line.get("SECOND LINE ADDRESS")),
                    )
                ),
                city=line["CITY"],
                state=line.get("STATE"),
                zip_code=zip5(line.get("FIVE DIGIT ZIP CODE")),
            )
        )
    return Read(rows, changed(result))


async def _washington(ask: Publishers) -> Read:
    result = await ask.get(_WA_PAGE)
    soup = BeautifulSoup(result.content, "html.parser")
    rows = []
    for line in soup.find_all("tr"):
        cells = line.find_all("td", recursive=False)
        if len(cells) not in (2, 3):
            continue
        first = cell_lines(cells[0])
        at = next((at for at, text in enumerate(first) if text.startswith("UBI")), None)
        last = " ".join(cell_lines(cells[-1]))
        if not at:
            continue
        spot = re.fullmatch(r"(.*?)\s*,\s*([A-Z]{2})\s*(\d{5})?.*", first[-1])
        facts = given(
            company_name=" ".join(first[:at]),
            secondary_id=f"UBI {number}" if (number := re.sub(r"\D", "", first[at])) else None,
            license_type="Asbestos abatement contractor",
            address=" ".join(first[at + 1 : -1]),
            city=spot[1] if spot else None,
            state=spot[2] if spot else None,
            zip_code=spot[3] if spot else None,
        )
        if len(cells) == 2:
            facts |= {"status_stated": "Revoked", "revoked_on": iso_day(last)}
        else:
            found = re.fullmatch(r"(ABCN\d+)\s*(\d+/\d+/\d{4})", last)
            if not found:
                raise UpstreamError("Washington shows its asbestos certificates in another way")
            phones = filter(None, map(phone_number, cell_lines(cells[1])))
            facts |= given(
                license_number=found[1], expiration_date=iso_day(found[2]), phone=next(phones, None)
            )
        rows.append(facts)
    dated = re.search(r"last updated ([A-Z][a-z]+ \d+, \d{4})", soup.get_text(" "))
    updated = datetime.strptime(dated[1], "%B %d, %Y").date().isoformat() if dated else None
    return Read(rows, updated)


ASBESTOS = Trade(
    provider=_PROVIDER,
    name="asbestos removal",
    rows="contractors",
    industry="Environmental remediation",
    identifier="asbestos_license",
    lists=(
        LicenseList(
            "CA",
            "California Department of Industrial Relations (Cal/OSHA)",
            _CA_PAGE,
            _california,
        ),
        LicenseList(
            "DE",
            "Delaware Division of Facilities Management",
            "https://data.delaware.gov/d/f677-ahd9",
            _delaware,
            "Delaware also lists firms that only inspect or test. license_type tells them apart.",
        ),
        LicenseList(
            "FL",
            "Florida Department of Business and Professional Regulation",
            _FL_FILE,
            _florida,
            "A Florida asbestos business can be a consultant or a contractor. The file does not "
            "say which.",
            gives_status=True,
        ),
        LicenseList(
            "IL",
            "Illinois Department of Public Health",
            "https://illinois-edp.data.socrata.com/d/kt5u-9dcu",
            _illinois,
        ),
        LicenseList(
            "VA",
            "Virginia Department of Professional and Occupational Regulation",
            _VA_FILE,
            _virginia,
            "Virginia lists current licenses only.",
        ),
        LicenseList(
            "WA",
            "Washington State Department of Labor and Industries",
            _WA_PAGE,
            _washington,
            "Washington lists certified and revoked contractors, not those that let a certificate "
            "lapse.",
        ),
    ),
    closed={
        "NY": "The New York labor department shows its list of licensed asbestos contractors only "
        "in a report that asks for a sign-in. data.ny.gov has the certificates of single workers "
        "only.",
        "TX": "The Texas health department shows its asbestos licenses only in a search form that "
        "asks for a CAPTCHA.",
    },
)


class AsbestosContractorsAdapter(SourceAdapter):
    provider_id = _PROVIDER

    def __init__(self, http: HttpGateway) -> None:
        self._lists = LicenseLists(http, ASBESTOS)
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State licensed asbestos contractors",
            description=(
                "Licensed and certified asbestos abatement contractors from the official lists of "
                "California (Cal/OSHA), Delaware, Florida, Illinois, Virginia and Washington "
                "(L&I), with license number, status, expiration date, location and business phone."
            ),
            homepage=_CA_PAGE,
            license="Public state licensing records. Each state sets its own terms.",
            attribution="; ".join(one.agency for one in ASBESTOS.lists),
            capabilities=(
                CapabilityDescriptor(
                    id=_SEARCH,
                    summary=(
                        "Which companies are licensed to remove asbestos? Search the lists of "
                        "California, Delaware, Florida, Illinois, Virginia and Washington by "
                        "company, city, license number or expiration date."
                    ),
                    input_model=AsbestosContractorSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {_SEARCH}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == _SEARCH and isinstance(options, AsbestosContractorSearchInput):
            return await self._lists.search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [AsbestosContractorsAdapter(http)]
