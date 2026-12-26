"""Print the byte offsets that ``census_languages.py`` needs, for a new yearly release.

Download the three data files and the list of places named in that module, then run

    python scripts/census_blocks.py acsdt5y2024-c16001.dat acsdt5y2024-c16002.dat ...

One line for each kind of place: its prefix, the first byte, the byte after the last, and the rows.
"""

from __future__ import annotations

import sys


def main() -> None:
    for path in sys.argv[1:]:
        at = 0
        kinds: dict[str, list[int]] = {}
        with open(path, "rb") as lines:
            for line in lines:
                cells = line.split(b"|")
                geo_id = cells[0] if len(cells[0]) > 8 else cells[-5]
                kind = kinds.setdefault(geo_id[:7].decode(), [at, at, 0])
                at += len(line)
                kind[1:] = [at, kind[2] + 1]
        print(path, f"{at:,} bytes")
        for prefix, (start, end, rows) in kinds.items():
            print(f"  {prefix}  {start:_}  {end:_}  {rows:_}")


if __name__ == "__main__":
    main()
