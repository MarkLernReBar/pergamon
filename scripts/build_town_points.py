"""Rebuild where the towns, counties and ZIP codes of the US are, and the larger towns of Canada.

Usage: uv run python scripts/build_town_points.py FOLDER

FOLDER holds five public files of the US Census Bureau and one data wheel, unchanged:

- 2024_Gaz_place_national.txt, 2024_Gaz_cousubs_national.txt, 2024_Gaz_counties_national.txt and
  2024_Gaz_zcta_national.txt from the ZIP files at
  https://www2.census.gov/geo/docs/maps-data/data/gazetteer/2024_Gazetteer/
- national_place_by_county2020.txt from https://www2.census.gov/geo/docs/reference/codes2020/
- geonamescache-3.0.2-py3-none-any.whl from PyPI. It is read as an archive and never installed.

The industry directories use the result to leave out lists of a town that is far away.
"""

from __future__ import annotations

import csv
import json
import lzma
import math
import re
import sys
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from zipfile import ZipFile

from pergamon.providers.industry_directory_entries import fold_county, same_name

OUTPUT = Path(__file__).parents[1] / "src/pergamon/data/town_points.json.xz"
# States where people write the township or the New England town as the city of an address.
_TOWNSHIPS = frozenset("CT ME MA NH RI VT NY NJ PA MI OH WI MN IN".split())
_KINDS = re.compile(
    r"(?i) (city and borough|charter township|consolidated government|metropolitan government|"
    r"metro government|unified government|metro township|urban county|city|town|village|borough|"
    r"township|municipality|corporation|CDP|comunidad|zona urbana|plantation|location|grant|gore|"
    r"purchase|reservation)$"
)
# GeoNames numbers the provinces of Canada.
_PROVINCES = {
    **{"01": "AB", "02": "BC", "03": "MB", "04": "NB", "05": "NL", "07": "NS", "08": "ON"},
    **{"09": "PE", "10": "QC", "11": "SK", "12": "YT", "13": "NT", "14": "NU"},
}


def names_of(printed: str) -> set[str]:
    """Every way an address may write a census name, such as Nashville for Nashville-Davidson."""
    name = printed.replace(" (balance)", "")
    alias = re.search(r"\((.+?)\)", name)
    name = re.sub(r"\s*\(.+?\)", "", name)
    bare = _KINDS.sub("", name)
    found = {bare, *([alias[1]] if alias else [])}
    if re.search(r"(?i)government|urban county|county$", name) or printed.endswith("(balance)"):
        found.add(re.split(r"[-/]", bare)[0])
    if bare.endswith(" City") and name != bare:
        found.add(bare.removesuffix(" City"))
    return {key for text in found if (key := same_name(text))}


def rows(path: Path, sign: str) -> Iterator[dict[str, str]]:
    with path.open(encoding="utf-8-sig", newline="") as text:
        for row in csv.DictReader(text, delimiter=sign):
            yield {key.strip(): (value or "").strip() for key, value in row.items() if key}


def spot(row: dict[str, str]) -> list[int]:
    """Latitude and longitude in steps of a fiftieth degree, and the reach in half miles."""
    reach = math.sqrt(float(row["ALAND_SQMI"]) / math.pi)
    return point(float(row["INTPTLAT"]), float(row["INTPTLONG"]), reach)


def point(lat: float, lon: float, reach: float) -> list[int]:
    return [round(lat * 50), round(lon * 50), math.ceil(reach * 2)]


def build(folder: Path) -> dict[str, dict[str, str]]:
    counties: dict[str, dict[str, list[int]]] = defaultdict(dict)
    names: dict[str, str] = {}
    for row in rows(folder / "2024_Gaz_counties_national.txt", "\t"):
        name = fold_county(row["NAME"])
        counties[row["USPS"]][name] = spot(row)
        names[row["GEOID"]] = name
    inside: dict[str, set[str]] = defaultdict(set)
    for row in rows(folder / "national_place_by_county2020.txt", "|"):
        inside[row["STATEFP"] + row["PLACEFP"]].add(fold_county(row["COUNTYNAME"]))
    towns: dict[str, dict[tuple[int, ...], tuple[set[str], set[str]]]] = defaultdict(dict)
    for row in rows(folder / "2024_Gaz_place_national.txt", "\t"):
        held = towns[row["USPS"]].setdefault(tuple(spot(row)), (set(), set()))
        held[0].update(names_of(row["NAME"]))
        held[1].update(inside.get(row["GEOID"], ()))
    known = {
        (state, name, county)
        for state, held_towns in towns.items()
        for called, where in held_towns.values()
        for name in called
        for county in where
    }
    for row in rows(folder / "2024_Gaz_cousubs_national.txt", "\t"):
        if row["USPS"] in _TOWNSHIPS and "not defined" not in row["NAME"]:
            state, county = row["USPS"], names[row["GEOID"][:5]]
            if new := {n for n in names_of(row["NAME"]) if (state, n, county) not in known}:
                held = towns[state].setdefault(tuple(spot(row)), (set(), set()))
                held[0].update(new)
                held[1].add(county)
    data: dict[str, dict[str, str]] = {"counties": {}, "towns": {}, "zips": {}}
    for state, held_counties in sorted(counties.items()):
        order = {name: n for n, name in enumerate(sorted(held_counties))}
        # Connecticut gave its counties up. People still name them.
        lost = {name for _, where in towns[state].values() for name in where} - order.keys()
        order |= {name: len(order) + n for n, name in enumerate(sorted(lost))}
        data["counties"][f"US-{state}"] = ";".join(
            ",".join([name, *map(str, held_counties.get(name, ()))]) for name in order
        )
        data["towns"][f"US-{state}"] = ";".join(
            f"{'/'.join(sorted(called))},{at[0]},{at[1]},{at[2]},"
            + ".".join(str(order[name]) for name in sorted(where))
            for at, (called, where) in sorted(towns[state].items(), key=lambda t: sorted(t[1][0]))
            if called
        )
    zips: dict[str, list[str]] = defaultdict(list)
    for row in rows(folder / "2024_Gaz_zcta_national.txt", "\t"):
        zips[row["GEOID"][:3]].append(",".join([row["GEOID"][3:], *map(str, spot(row))]))
    data["zips"] = {start: ";".join(held) for start, held in sorted(zips.items())}
    with ZipFile(folder / "geonamescache-3.0.2-py3-none-any.whl") as files:
        cities = json.loads(files.read("geonamescache/data/cities15000.json"))
    canada: dict[str, list[str]] = defaultdict(list)
    for city in sorted(cities.values(), key=lambda c: str(c["name"])):
        if city["countrycode"] == "CA" and (code := _PROVINCES.get(city["admin1code"])):
            # GeoNames gives no size. A town of 100,000 people reaches about four miles.
            reach = min(12, math.sqrt(city["population"] / 6000))
            at = point(city["latitude"], city["longitude"], reach)
            canada[f"CA-{code}"].append(f"{same_name(city['name'])},{at[0]},{at[1]},{at[2]},")
    data["towns"] |= {code: ";".join(held) for code, held in sorted(canada.items())}
    return data


if __name__ == "__main__":
    text = json.dumps(build(Path(sys.argv[1])), separators=(",", ":"), ensure_ascii=False)
    OUTPUT.write_bytes(lzma.compress(text.encode(), preset=9 | lzma.PRESET_EXTREME))
    print(f"{OUTPUT.name}: {len(text):,} letters, {OUTPUT.stat().st_size:,} bytes")
