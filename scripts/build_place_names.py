"""Rebuild the ambiguous place-name index from a pinned geonamescache data wheel.

Usage: uv run python scripts/build_place_names.py /path/to/geonamescache-3.0.2-py3-none-any.whl
The wheel is read as an archive. It is never installed or executed.
"""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from pathlib import Path
from zipfile import ZipFile

from pydantic import BaseModel, TypeAdapter

SHA256 = "b830e8942f2d58c7e68782dcf4dff2ffe8c4104a35ee881ed1ad4023cefcdba4"
OUTPUT = Path(__file__).parents[1] / "src/pergamon/data/ambiguous_places.json"


class City(BaseModel):
    name: str
    countrycode: str
    admin1code: str


def build(wheel: Path) -> list[str]:
    if hashlib.sha256(wheel.read_bytes()).hexdigest() != SHA256:
        raise ValueError("Expected the published geonamescache 3.0.2 wheel")
    with ZipFile(wheel) as files:
        data = files.read("geonamescache/data/cities15000.json")
    cities = TypeAdapter(dict[str, City]).validate_json(data)
    regions: defaultdict[str, set[tuple[str, str]]] = defaultdict(set)
    for city in cities.values():
        regions[city.name.casefold()].add((city.countrycode, city.admin1code))
    return sorted(name for name, areas in regions.items() if len(areas) > 1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("wheel", type=Path)
    names = build(parser.parse_args().wheel)
    OUTPUT.write_text(json.dumps(names, ensure_ascii=False, indent=2) + "\n")
    print(f"Wrote {len(names)} names")
