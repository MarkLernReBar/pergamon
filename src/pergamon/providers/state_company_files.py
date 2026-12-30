"""The company lists of Texas and Iowa, read by ``state_companies``.

- Texas has no open file from its Secretary of State. The Comptroller posts every company set
  up for franchise tax, with the charter date and whether it may still do business.
- Iowa posts every active company as one ZIP file of about 105 MB, new each day. It takes no byte
  ranges and has no search, so the file is read whole and kept in memory.
"""

from __future__ import annotations

import asyncio
import csv
import io
import zipfile
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.bulk_files import Memory, free_memory, read_file

IOWA_HOST = "idh-be.iowa.gov"
IOWA_FILE = f"https://{IOWA_HOST}/api/v1/datasets/554/rows.csv"
IOWA_PAGE = "https://data.iowa.gov/catalog/dataset/554"
_IOWA_BYTES = 260_000_000
_IOWA_UNPACKED = 4_000_000_000
_IOWA_LEAST = 100_000  # The list had 354,368 companies in December 2026.
IOWA_COLUMNS = (
    "corp_number legal_name corporation_type effective_date registered_agent ra_address_1 "
    "ra_address_2 ra_city ra_state ra_zip home_office ho_address_1 ho_address_2 ho_city ho_state "
    "ho_zip ho_country"
).split()

# The Comptroller's own record layout, which is attached to the table.
TEXAS_TYPES = {
    "AB": "TEXAS BUSINESS ASSOCIATION",
    "AC": "FOREIGN BUSINESS ASSOCIATION",
    "AF": "FOREIGN PROFESSIONAL ASSOCIATION",
    "AP": "TEXAS PROFESSIONAL ASSOCIATION",
    "AR": "OTHER ASSOCIATION",
    "C": "CORPORATION",
    "CF": "FOREIGN PROFIT CORPORATION",
    "CI": "FOREIGN LIMITED LIABILITY COMPANY",
    "CL": "TEXAS LIMITED LIABILITY COMPANY",
    "CM": "FOREIGN NONPROFIT CORPORATION",
    "CN": "TEXAS NONPROFIT CORPORATION",
    "CP": "TEXAS PROFESSIONAL CORPORATION",
    "CR": "TEXAS INSURANCE CORPORATION",
    "CS": "FOREIGN INSURANCE CORPORATION",
    "CT": "TEXAS PROFIT CORPORATION",
    "CU": "FOREIGN PROFESSIONAL CORPORATION",
    "CW": "TEXAS RAILROAD CORPORATION",
    "CX": "FOREIGN RAILROAD CORPORATION",
    "HF": "FOREIGN HOLDING COMPANY",
    "J": "JOINT VENTURE",
    "L": "LIMITED LIABILITY COMPANY",
    "M": "LIMITED LIABILITY PARTNERSHIP",
    "P": "GENERAL PARTNERSHIP",
    "PB": "GENERAL PARTNERSHIP OF BUSINESSES",
    "PF": "FOREIGN LIMITED PARTNERSHIP",
    "PI": "GENERAL PARTNERSHIP OF PERSONS",
    "PL": "TEXAS LIMITED PARTNERSHIP",
    "PV": "TEXAS JOINT VENTURE",
    "PW": "FOREIGN JOINT VENTURE",
    "PX": "TEXAS LIMITED LIABILITY PARTNERSHIP",
    "PY": "FOREIGN LIMITED LIABILITY PARTNERSHIP",
    "TF": "FOREIGN BUSINESS TRUST",
    "TH": "TEXAS REAL ESTATE INVESTMENT TRUST",
    "TI": "FOREIGN REAL ESTATE INVESTMENT TRUST",
    "TR": "TRUST",
}
TEXAS_RIGHTS = {
    "A": "Active",
    "D": "Active, may end its registration",
    "N": "Forfeited",
    "I": "Franchise tax ended by the state",
    "U": "Franchise tax not set up",
    "": "Franchise tax ended",
}
TEXAS_CHARTERS = {
    "A": "Active",
    "B": "Consolidated",
    "C": "Converted",
    "D": "Dissolved",
    "E": "Expired",
    "F": "Forfeited for franchise tax",
    "I": "Closed by the FDIC",
    "J": "Charter pulled",
    "K": "Forfeited for its registered agent",
    "L": "Forfeited for its registered office",
    "M": "Merged",
    "N": "Forfeited for an unpaid check",
    "P": "Forfeited by a court",
    "R": "Reinstated",
    "T": "Terminated",
    "W": "Withdrawn",
    "Y": "Ended before 1969 records were moved",
    "Z": "Ended before 1983 records were moved",
}
# The Comptroller numbers its counties by the alphabet.
TEXAS_COUNTIES = (
    "Anderson,Andrews,Angelina,Aransas,Archer,Armstrong,Atascosa,Austin,Bailey,Bandera,Bastrop,"
    "Baylor,Bee,Bell,Bexar,Blanco,Borden,Bosque,Bowie,Brazoria,Brazos,Brewster,Briscoe,Brooks,"
    "Brown,Burleson,Burnet,Caldwell,Calhoun,Callahan,Cameron,Camp,Carson,Cass,Castro,Chambers,"
    "Cherokee,Childress,Clay,Cochran,Coke,Coleman,Collin,Collingsworth,Colorado,Comal,Comanche,"
    "Concho,Cooke,Coryell,Cottle,Crane,Crockett,Crosby,Culberson,Dallam,Dallas,Dawson,Deaf Smith,"
    "Delta,Denton,DeWitt,Dickens,Dimmit,Donley,Duval,Eastland,Ector,Edwards,Ellis,El Paso,Erath,"
    "Falls,Fannin,Fayette,Fisher,Floyd,Foard,Fort Bend,Franklin,Freestone,Frio,Gaines,Galveston,"
    "Garza,Gillespie,Glasscock,Goliad,Gonzales,Gray,Grayson,Gregg,Grimes,Guadalupe,Hale,Hall,"
    "Hamilton,Hansford,Hardeman,Hardin,Harris,Harrison,Hartley,Haskell,Hays,Hemphill,Henderson,"
    "Hidalgo,Hill,Hockley,Hood,Hopkins,Houston,Howard,Hudspeth,Hunt,Hutchinson,Irion,Jack,Jackson,"
    "Jasper,Jeff Davis,Jefferson,Jim Hogg,Jim Wells,Johnson,Jones,Karnes,Kaufman,Kendall,Kenedy,"
    "Kent,Kerr,Kimble,King,Kinney,Kleberg,Knox,Lamar,Lamb,Lampasas,La Salle,Lavaca,Lee,Leon,"
    "Liberty,Limestone,Lipscomb,Live Oak,Llano,Loving,Lubbock,Lynn,Madison,Marion,Martin,Mason,"
    "Matagorda,Maverick,McCulloch,McLennan,McMullen,Medina,Menard,Midland,Milam,Mills,Mitchell,"
    "Montague,Montgomery,Moore,Morris,Motley,Nacogdoches,Navarro,Newton,Nolan,Nueces,Ochiltree,"
    "Oldham,Orange,Palo Pinto,Panola,Parker,Parmer,Pecos,Polk,Potter,Presidio,Rains,Randall,"
    "Reagan,Real,Red River,Reeves,Refugio,Roberts,Robertson,Rockwall,Runnels,Rusk,Sabine,"
    "San Augustine,San Jacinto,San Patricio,San Saba,Schleicher,Scurry,Shackelford,Shelby,Sherman,"
    "Smith,Somervell,Starr,Stephens,Sterling,Stonewall,Sutton,Swisher,Tarrant,Taylor,Terrell,"
    "Terry,Throckmorton,Titus,Tom Green,Travis,Trinity,Tyler,Upshur,Upton,Uvalde,Val Verde,"
    "Van Zandt,Victoria,Walker,Waller,Ward,Washington,Webb,Wharton,Wheeler,Wichita,Wilbarger,"
    "Willacy,Williamson,Wilson,Winkler,Wise,Wood,Yoakum,Young,Zapata,Zavala"
).split(",")


@dataclass(frozen=True, slots=True)
class IowaFile:
    """Every active Iowa company, one string of columns for each to save memory."""

    lines: tuple[str, ...]
    by_number: dict[str, int]
    day: str

    @staticmethod
    def row(line: str) -> dict[str, str]:
        return dict(zip(IOWA_COLUMNS, line.split("\t"), strict=True))

    def get(self, numbers: Iterable[str]) -> dict[str, dict[str, str]]:
        return {
            one: self.row(self.lines[self.by_number[one]])
            for one in numbers
            if one in self.by_number
        }


def parse_iowa(content: bytes) -> IowaFile:
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            (name,) = archive.namelist()
            if archive.getinfo(name).file_size > _IOWA_UNPACKED:
                raise ValueError("The unpacked list is too large")
            day = date(*archive.getinfo(name).date_time[:3]).isoformat()
            with archive.open(name) as member:
                reader = csv.reader(io.TextIOWrapper(member, "utf-8-sig", newline=""))
                header = next(reader)
                at = [header.index(column) for column in IOWA_COLUMNS]
                lines = tuple(
                    "\t".join(" ".join(row[i].split()) for i in at)
                    for row in reader
                    if len(row) == len(header)
                )
    except (zipfile.BadZipFile, ValueError, StopIteration, UnicodeDecodeError, csv.Error) as exc:
        raise UpstreamError(
            "The Iowa company list has another form than expected, so this is not evidence that no "
            "company fits"
        ) from exc
    return IowaFile(lines, {line.split("\t", 1)[0]: at for at, line in enumerate(lines)}, day)


async def load_iowa(http: HttpGateway, settings: Settings, memory: Memory) -> IowaFile:
    async def build() -> IowaFile:
        held = await read_file(
            http,
            settings,
            provider="Iowa Data Hub",
            url=IOWA_FILE,
            allowed_hosts=(IOWA_HOST,),
            max_bytes=_IOWA_BYTES,
            whole=True,
        )
        listed = await asyncio.to_thread(parse_iowa, held.content)
        if len(listed.lines) < _IOWA_LEAST:
            raise UpstreamError(
                f"The Iowa company list holds only {len(listed.lines):,} companies, so part of it "
                "is missing"
            )
        del held
        free_memory()
        return listed

    return await memory.remember("iowa", build)
