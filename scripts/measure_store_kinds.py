"""Measure which chains list one store as several places, for ``data/store_kinds.json``.

Some store finders list the pharmacy, the fuel pumps and the shop of one address as places of
their own. A count of places then doubles the chain. This script reads the newest good file of
every crawler that has a large brand in a few countries, counts the stores and keeps the brands
where the two numbers differ. Run it every few months:

    uv run python scripts/measure_store_kinds.py [--only CRAWLER ...] [--limit N]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import zlib
from collections import defaultdict
from pathlib import Path
from typing import Any

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.providers.store_locations import (
    StoreLocationsAdapter,
    _count_stores,
    _parse,
    _Source,
    _sources,
)

OUT = Path(__file__).parents[1] / "src/pergamon/data/store_kinds.json"
COUNTRIES = ("US", "CA", "GB", "AU")
FEWEST_PLACES = 100
SAME = 0.97  # Closer than this is a doubled row here and there, and not a second kind.


def measure(content: bytes, brand: Any, source: _Source) -> dict[str, Any]:
    """Places, stores and other kinds by country for one brand of a file."""
    rows, _, whole, _ = _parse(zlib.compress(content, 1), brand, "all", source)
    by_country: defaultdict[str, list[Any]] = defaultdict(list)
    for row in rows:
        by_country[str(row["country"] or "")].append(row)
    found = {}
    for country in COUNTRIES:
        held = by_country.get(country, [])
        stores, others = _count_stores(held)
        if whole and len(held) >= FEWEST_PLACES and 0 < stores < SAME * len(held):
            found[country] = (len(held), stores, dict(others.most_common(4)))
    return found


async def main(only: set[str], limit: int | None) -> None:
    http = HttpGateway(Settings(), resolve_dns=False)
    adapter = StoreLocationsAdapter(Settings(), http)
    catalog = await adapter._catalog(await adapter._history())
    wanted: defaultdict[str, dict[str, tuple[Any, _Source]]] = defaultdict(dict)
    for brand in catalog.brands.values():
        for country in COUNTRIES:
            for source in _sources(brand, country, catalog.runs):
                if brand.code and source.count >= FEWEST_PLACES:
                    if not only or source.crawler in only:
                        wanted[source.crawler].setdefault(brand.code, (brand, source))
    kept = [row for row in json.loads(OUT.read_text())["rows"] if only and row[0] not in only]
    names = sorted(wanted)[:limit]
    for number, crawler in enumerate(names):
        for code, (brand, source) in wanted[crawler].items():
            content = await adapter._file(source)
            if isinstance(content, str):
                print(crawler, content)
                break
            for country, (places, stores, others) in measure(
                zlib.decompress(content), brand, source
            ).items():
                row = [crawler, code, country, source.run[:10], places, stores, others]
                kept.append(row)
                print(f"{number}/{len(names)}", brand.name, row, flush=True)
        adapter._files = type(adapter._files)(60)
        await asyncio.sleep(0.5)
    kept.sort(key=lambda row: row[:3])
    lines = ",\n".join(json.dumps(row) for row in kept)
    OUT.write_text(f'{{"rows": [\n{lines}\n]}}\n')
    print(f"{len(kept)} brands with several places at a store")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--only", nargs="*", default=[])
    parser.add_argument("--limit", type=int)
    options = parser.parse_args()
    asyncio.run(main(set(options.only), options.limit))
