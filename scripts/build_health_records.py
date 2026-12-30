"""Build the two prepared files behind ``health-record-systems``.

The publisher posts the clinician file as four CSV files of 80 MB each per year, too large to read
for one question. This script keeps the clinician number, the reporting group and the certified
products, and drops the rest. It also joins the CMS list of hospitals with what the developers
themselves publish.

Download these files into one folder first. Nothing here contacts a publisher.

- ``puf/2024/*.csv`` and ``puf/2023/*.csv`` from github.com/onc-healthit/onc-open-data, named
  ``2024-1.csv`` to ``2024-4.csv`` and ``2023-1.csv`` to ``2023-4.csv``.
- One daily file of ``lantern-daily-data`` from the same place, as ``lantern.csv``.
- The CMS table "Promoting Interoperability - Hospital" (f4ga-b9gx), as ``hospitals.json``.
- ``H80-2025.xlsx`` and ``LAL-2025.xlsx`` from data.hrsa.gov.

    python scripts/build_health_records.py FOLDER --read 2026-12-25
"""

from __future__ import annotations

import argparse
import csv
import json
import lzma
from array import array
from collections import Counter, defaultdict
from pathlib import Path

import openpyxl

from pergamon.banks import US_STATES
from pergamon.providers.health_records import (
    ADD_ONS,
    CLINICIAN_FILE,
    HOSPITAL_FAMILIES,
    HOSPITAL_FILE,
    name_key,
    pack_clinicians,
    record_system,
)

DATA = Path(__file__).parent.parent / "src" / "pergamon" / "data"
PRESET = 9 | lzma.PRESET_EXTREME
# Words that many unrelated hospitals have in their names.
ENDINGS = frozenset(
    "HEALTH HEALTHCARE SYSTEM SYSTEMS HOSPITAL HOSPITALS CLINIC CLINICS CENTER MEDICAL SERVICES "
    "NETWORK CARE GROUP RESOURCES".split()
)
COMMON = (
    ENDINGS
    | frozenset(
        "SAINT MEMORIAL COMMUNITY GENERAL REGIONAL COUNTY CITY MERCY BAPTIST METHODIST UNIVERSITY "
        "NORTH SOUTH EAST WEST NORTHERN SOUTHERN GOOD SAMARITAN NATIONAL VALLEY LAKE PROVIDENCE "
        "TRINITY CHRISTIAN CATHOLIC JOSEPH MARY MARYS JOSEPHS LUKES JOHNS FRANCIS ANTHONY VINCENT "
        "CHILDRENS COLUMBIA JEFFERSON FRANKLIN LINCOLN UNITED FIRST UNION LIBERTY".split()
    )
    | frozenset(word.upper() for state in US_STATES for word in state.split())
)


def clinicians(folder: Path, year: int) -> dict[str, object]:
    products: dict[tuple[int, str, str, str, str], set[tuple[str, str]]] = defaultdict(set)
    for part in range(1, 5):
        with open(folder / f"{year}-{part}.csv", encoding="utf-8-sig") as lines:
            for row in csv.DictReader(lines):
                group = (row["grp_key"], row["participation_type"])
                place = (row["practice_state_or_us_territory"], row["practice_size"])
                products[(int(row["npi"]), *group, *place)].add((row["developer"], row["product"]))
    order = {
        key: n
        for n, (key, _) in enumerate(
            Counter((k[1:], frozenset(v)) for k, v in products.items()).most_common()
        )
    }
    sets = {v: n for n, v in enumerate(dict.fromkeys(products for _, products in order))}
    rows = sorted((k[0], order[(k[1:], frozenset(v))]) for k, v in products.items())
    return {
        "groups": [
            [kind, state, int(size), sets[chosen]] for (_, kind, state, size), chosen in order
        ],
        "sets": [sorted(list(pair) for pair in chosen) for chosen in sets],
        "npis": array("I", [npi for npi, _ in rows]),
        "members": array("H", [group for _, group in rows]),
    }


def health_center_votes(folder: Path) -> dict[str, Counter[str]]:
    """Health centers name both their vendor and the certification ID of their system."""
    votes: dict[str, Counter[str]] = defaultdict(Counter)
    for name in ("H80-2025.xlsx", "LAL-2025.xlsx"):
        sheet = openpyxl.load_workbook(folder / name, read_only=True)["HITInformation"]
        rows = sheet.iter_rows(values_only=True)
        head = [str(cell) for cell in next(rows)]
        next(rows)
        vendor, number = head.index("Tehr_L1a1_Ca"), head.index("Tehr_L1a4_Ca")
        for row in rows:
            family = record_system(str(row[vendor]))
            if len(str(row[number]).strip()) == 15 and family in HOSPITAL_FAMILIES:
                votes[str(row[number]).strip()][family] += 1
    return votes


def system_names(name: str) -> set[str]:
    """A customer name, and the shorter start that the names of its hospitals often share."""
    words = name_key(name).split()
    out = {" ".join(words)}
    while words and words[-1] in ENDINGS:
        words.pop()
    distinct = any(len(word) > 3 and word not in COMMON for word in words)
    return out | {" ".join(words)} if distinct else set()


def families_of(name: str, systems: dict[str, set[str]]) -> set[str]:
    """The developers that list the longest start of this hospital name."""
    words = name_key(name).split()
    starts = (" ".join(words[:n]) for n in range(len(words), 0, -1))
    return next((systems[start] for start in starts if start in systems), set())


def hospitals(folder: Path) -> list[dict[str, object]]:
    rows = json.loads((folder / "hospitals.json").read_text("utf-8"))
    by_name = defaultdict(list)
    for row in rows:
        by_name[name_key(row["facility_name"])].append(row["facility_id"])
    named: dict[str, set[str]] = defaultdict(set)
    systems: dict[str, set[str]] = defaultdict(set)
    with open(folder / "lantern.csv", encoding="utf-8-sig") as lines:
        for row in csv.DictReader(lines):
            family = record_system(row["api_developer_name"])
            if family not in HOSPITAL_FAMILIES or row["api_developer_name"] in ADD_ONS:
                continue
            for name in row["api_information_source_name"].split(";"):
                # Many hospitals share a name such as Memorial Hospital. Those prove nothing.
                if len(ids := by_name.get(name_key(name), ())) == 1:
                    named[ids[0]].add(family)
                for start in system_names(name):
                    systems[start].add(family)
    votes = health_center_votes(folder)
    shared = Counter(row["cehrt_id"] for row in rows)
    for row in rows:
        if len(found := named.get(row["facility_id"], ())) == 1:
            votes[row["cehrt_id"]][next(iter(found))] += 1
        elif not found:
            if len(families := families_of(row["facility_name"], systems)) == 1:
                votes[row["cehrt_id"]][next(iter(families))] += 1
    out = []
    for row in rows:
        number = row["cehrt_id"] if row["cehrt_id"].startswith("20") else None
        found = sorted(named.get(row["facility_id"], ()))
        count = votes[row["cehrt_id"]] if number else Counter()
        best, agree = count.most_common(1)[0] if count else (None, 0)
        total = count.total()
        system = basis = None
        if agree >= 5 and agree >= 0.85 * total:
            system, basis = best, "same_certification_id"
            if found == [best]:
                basis = "developer_list_and_certification_id"
        elif len(found) == 1:
            system, basis = found[0], "developer_list"
        elif agree >= 2 and agree == total:
            system, basis = best, "same_certification_id"
        out.append(
            {
                "ccn": row["facility_id"],
                "name": row["facility_name"],
                "street": row["address"],
                "city": row["citytown"],
                "state": row["state"],
                "zip": row["zip_code"],
                "county": row["countyparish"],
                "phone": row["telephone_number"],
                "certification_id": number,
                "shared_by": shared[row["cehrt_id"]] if number else None,
                "meets_program": row["meets_criteria_for_promoting_interoperability_of_ehrs"],
                "period": [row["start_date"], row["end_date"]],
                "named_by": found,
                "system": system,
                "basis": basis,
                "agreeing": agree if basis and "certification" in basis else None,
                "disagreeing": total - agree if basis and "certification" in basis else None,
            }
        )
    return out


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("--read", required=True, help="Day the files were read, as YYYY-MM-DD")
    args = parser.parse_args()
    years = {year: clinicians(args.folder, year) for year in (2023, 2024)}
    packed = lzma.compress(pack_clinicians(years, args.read), preset=PRESET)
    (DATA / CLINICIAN_FILE).write_bytes(packed)
    found = hospitals(args.folder)
    text = json.dumps({"read": args.read, "hospitals": found}, separators=(",", ":"))
    (DATA / HOSPITAL_FILE).write_bytes(lzma.compress(text.encode(), preset=PRESET))
    print(len(packed), (DATA / HOSPITAL_FILE).stat().st_size)
    print(Counter(row["basis"] for row in found), Counter(row["system"] for row in found))


if __name__ == "__main__":
    main()
