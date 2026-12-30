"""Florida's public lodging licences, with the units on each one.

The state licenses hotels, motels, apartment buildings and vacation rentals, and publishes seven
files, one per region, every week. Each licence gives the holder, the trading name, the number of
units and, for a vacation rental manager, one row per home. The file repeats the units of the
licence on every row, so a licence is counted once.

Hotels and rental managers both read these files. They share one copy per gateway.
"""

from __future__ import annotations

import asyncio
import csv
import io
import re
from dataclasses import dataclass
from datetime import date, datetime
from email.utils import parsedate_to_datetime
from sys import intern
from typing import NamedTuple
from weakref import WeakKeyDictionary

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.bulk_files import Memory, free_memory

HOST = "www2.myfloridalicense.com"
PAGE = f"https://{HOST}/hotels-restaurants/public-records/"
PUBLISHER = "Florida Department of Business and Professional Regulation"
LICENSE = (
    "Florida public record. The state publishes the file for download and states no licence or "
    "guarantee."
)
URLS = tuple(
    f"https://{HOST}/sto/file_download/extracts/hrlodge{region}.csv" for region in range(1, 8)
)
_MAX_FILE_BYTES = 45_000_000
_TIMEOUT_SECONDS = 90.0
_TTL_SECONDS = 12 * 3_600
# A few rows a file have a comma or a line break in the wrong place.
_MOST_BROKEN = 0.01

_COLUMNS = (
    "Board Code",
    "License Type Code",
    "Licensee Name",
    "Rank Code",
    "Modifier Code",
    "Mailing Name",
    "Mailing Street Address",
    "Mailing Address Line 2",
    "Mailing Address Line 3",
    "Mailing City",
    "Mailing State Code",
    "Mailing Zip Code",
    "Primary Phone Number",
    "Mailing County Code",
    "Business Name",
    "Filler",
    "Location Street Address",
    "Location Address Line 2",
    "Location Address Line 3",
    "Location City",
    "Location State Code",
    "Location Zip Code",
    "Location County Code",
    "Location County",
    "Secondary Phone Number",
    "District",
    "Region",
    "License Number",
    "Primary Status Code",
    "Secondary Status Code",
    "License Expiry Date",
    "Last Inspection Date",
    "Number of Seats or Rental Units",
    "Base Risk Level",
    "Secondary Risk Level",
)
_AT = {name: number for number, name in enumerate(_COLUMNS)}

RANKS = {
    "HOTL": "hotel",
    "MOTL": "motel",
    "BNB": "bed and breakfast",
    "NAPT": "apartments",
    "TAPT": "transient apartments",
    "NRMH": "rooming house",
    "TRMH": "transient rooming house",
    "CNDO": "vacation rental condominium",
    "DWEL": "vacation rental dwelling",
}
HOTELS = frozenset({"HOTL", "MOTL", "BNB"})
APARTMENTS = frozenset({"NAPT", "TAPT"})
VACATION_RENTALS = frozenset({"CNDO", "DWEL"})
KINDS = {"CLCT": "collective", "GRP": "group", "SNGL": "single"}
_CURRENT = "20"


class Home(NamedTuple):
    street: str
    unit: str
    city: str
    zip: str
    county: str


@dataclass(frozen=True, slots=True)
class LodgingLicense:
    number: str
    rank: str
    kind: str
    holder: str
    trading_name: str
    mail_name: str
    mail_city: str
    mail_state: str
    phone: str
    site_phone: str
    units: int | None
    current: bool
    expires: str | None
    inspected: str | None
    url: str
    # One text per home, as there are more than 200,000. Read them with ``homes``.
    places: tuple[str, ...]

    @property
    def homes(self) -> list[Home]:
        return [Home(*place.split("\t")) for place in self.places]


@dataclass(frozen=True, slots=True)
class LodgingRegister:
    licenses: tuple[LodgingLicense, ...]
    updated: str | None
    unreadable_rows: int


def _day(text: str) -> str | None:
    try:
        return datetime.strptime(text, "%m/%d/%Y").date().isoformat() if text else None
    except ValueError:
        return None


def _broken(row: list[str]) -> bool:
    return (
        len(row) != len(_COLUMNS)
        or row[_AT["Board Code"]] != "200"
        or row[_AT["Rank Code"]] not in RANKS
        or not re.fullmatch(r"\d+", row[_AT["Primary Status Code"]])
        or not re.fullmatch(r"\d*", row[_AT["Number of Seats or Rental Units"]])
        or not row[_AT["License Number"]]
    )


def parse(text: str, url: str) -> tuple[list[LodgingLicense], int]:
    """The licences of one regional file and how many rows could not be read."""
    rows = csv.reader(io.StringIO(text.removeprefix("\ufeff"), newline=""))
    if tuple(next(rows, ())) != _COLUMNS:
        raise UpstreamError("Florida did not send the expected lodging licence file")
    held: dict[str, tuple[list[str], list[str]]] = {}
    broken = read = 0
    for row in rows:
        read += 1
        if _broken(row):
            broken += 1
            continue
        row = [" ".join(cell.split()) for cell in row]
        place = "\t".join(
            row[_AT[f"Location {name}"]]
            for name in ("Street Address", "Address Line 2", "City", "Zip Code", "County")
        )
        held.setdefault(row[_AT["License Number"]], (row, []))[1].append(place)
    if not held or broken > max(5, read * _MOST_BROKEN):
        raise UpstreamError("Florida sent a lodging licence file that cannot be read")
    found = []
    for number, (row, places) in held.items():
        units = row[_AT["Number of Seats or Rental Units"]]
        found.append(
            LodgingLicense(
                number=number,
                rank=intern(row[_AT["Rank Code"]]),
                kind=KINDS.get(row[_AT["Modifier Code"]], ""),
                holder=intern(row[_AT["Licensee Name"]]),
                trading_name=intern(row[_AT["Business Name"]]),
                mail_name=intern(row[_AT["Mailing Name"]]),
                mail_city=intern(row[_AT["Mailing City"]]),
                mail_state=intern(row[_AT["Mailing State Code"]]),
                phone=row[_AT["Primary Phone Number"]],
                site_phone=row[_AT["Secondary Phone Number"]],
                units=int(units) if units and int(units) else None,
                current=row[_AT["Primary Status Code"]] == _CURRENT,
                expires=_day(row[_AT["License Expiry Date"]]),
                inspected=_day(row[_AT["Last Inspection Date"]]),
                url=url,
                places=tuple(places),
            )
        )
    return found, broken


class FloridaLodging:
    def __init__(self) -> None:
        self._memory = Memory(_TTL_SECONDS)

    async def read(self, http: HttpGateway) -> LodgingRegister:
        return await self._memory.remember("licenses", lambda: self._build(http))

    async def _build(self, http: HttpGateway) -> LodgingRegister:
        licenses: dict[str, LodgingLicense] = {}
        days: list[date] = []
        broken = 0
        for url in URLS:  # One after another, so only one file is held at a time.
            result = await http.get(
                url,
                allowed_hosts=(HOST,),
                timeout_seconds=_TIMEOUT_SECONDS,
                max_bytes=_MAX_FILE_BYTES,
            )
            ensure_success(result, provider=PUBLISHER)
            text = result.content.decode("utf-8", errors="replace")
            found, lost = await asyncio.to_thread(parse, text, url)
            broken += lost
            licenses |= {row.number: row for row in found}
            if stamp := result.header("last-modified"):
                try:
                    days.append(parsedate_to_datetime(stamp).date())
                except ValueError:
                    continue
        free_memory()
        updated = min(days).isoformat() if len(days) == len(URLS) else None
        return LodgingRegister(tuple(licenses.values()), updated, broken)


# The gateway is the key and is not kept in the value, so both can be freed.
_SHARED: WeakKeyDictionary[HttpGateway, FloridaLodging] = WeakKeyDictionary()


async def read_florida_lodging(http: HttpGateway) -> LodgingRegister:
    """One copy per gateway, so that two providers never load the files twice."""
    return await _SHARED.setdefault(http, FloridaLodging()).read(http)
