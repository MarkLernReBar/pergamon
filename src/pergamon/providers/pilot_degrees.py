"""Colleges whose pilot degrees the FAA accepts for an airline licence with fewer hours.

Federal education codes do not tell a pilot degree apart. Some of the largest flight programs
report their graduates under aeronautics in general. The FAA keeps a list of the colleges it
authorized, with the name that each college gives its degree.
"""

from __future__ import annotations

import asyncio
import io
import re
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import pypdf

from pergamon.banks import US_STATES
from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.bulk_files import Memory, read_file

HOST = "www.faa.gov"
URL = f"https://{HOST}/pilots/training/atp/media/Institutional_Authority_List.pdf"
_MAX_BYTES = 20_000_000
_COLUMNS = ("name", "location", "degree", "major", "date")
# Words over each column, to see a change of the layout.
_HEADINGS = ("Institution", "Location", "Degree", "Major", "Date")
_REVISED = re.compile(r"Revised:?\s*(\d{1,2}/\d{1,2}/\d{4})")
_DAY = re.compile(r"\b\d{1,2}/\d{1,2}/\d{4}\b")
_FLYING = re.compile(
    r"\b(?:pilot(?:s|ing)?|flight|flying|commercial aviation|"
    r"helicopters?|rotary|rotor\w*|fixed[ -]wing)\b",
    re.IGNORECASE,
)
_NOT_FLYING = re.compile(
    r"\b(?:unmanned|uas|flight (?:operations management|test|attendant|dispatch\w*))\b",
    re.IGNORECASE,
)


@dataclass(frozen=True, slots=True)
class PilotCollege:
    """One line of the FAA list."""

    name: str
    city: str
    state: str
    # Each degree with its subject, as the college calls them.
    subjects: tuple[str, ...]

    @property
    def flying(self) -> list[str]:
        """The subjects whose name says pilot or flight."""
        return [one for one in self.subjects if is_flying(one)]


@dataclass(frozen=True, slots=True)
class PilotList:
    revised: str | None
    colleges: tuple[PilotCollege, ...]


def is_flying(subject: str) -> bool:
    return bool(_FLYING.search(_NOT_FLYING.sub(" ", subject)))


def _lines(page: Any) -> list[tuple[float, float, str]]:
    """Every piece of text with its place, in the order of the file."""
    out: list[tuple[float, float, str]] = []

    def visit(text: str, outer: list[float], inner: list[float], font: Any, size: float) -> None:
        if text:
            x = inner[4] * outer[0] + outer[4]
            y = inner[5] * outer[3] + outer[5]
            out.append((x, y, text))

    page.extract_text(visitor_text=visit)
    return out


def _heading(pieces: list[tuple[float, float, str]]) -> tuple[list[float], float] | None:
    """Where the heading of each column starts, and how high the headings stand."""
    rows: dict[int, list[tuple[float, str]]] = {}
    for x, y, text in pieces:
        if text.strip():
            rows.setdefault(round(y), []).append((x, text))
    for y, row in rows.items():
        starts: list[float] = []
        for at, (x, _) in enumerate(row):
            ahead = re.sub(r"\s", "", "".join(text for _, text in row[at:]))
            if len(starts) < len(_HEADINGS) and ahead.startswith(_HEADINGS[len(starts)]):
                starts.append(x)
        if len(starts) == len(_HEADINGS):
            return starts, y
    return None


# Some lines start a little to the left of their column.
_SLACK = 2.5


def _columns(headings: list[float], pieces: list[tuple[float, float, str]]) -> list[float]:
    """Where the text of each column starts.

    A heading stands to the right of the text below it. Every line of a column starts at one place,
    so that place is the most common one between the heading before and this one.
    """
    seen = Counter(round(x) for x, _, text in pieces if text.strip())
    out = []
    before = 0.0
    for heading in headings:
        near = {x: n for x, n in seen.items() if before + 30 < x <= heading + 1}
        if not near:
            raise UpstreamError("The FAA list of colleges has a new layout that this reader lacks")
        out.append(max(near, key=lambda x: near[x]) - _SLACK)
        before = heading
    return out


def read_list(content: bytes) -> PilotList:
    try:
        pages = [_lines(page) for page in pypdf.PdfReader(io.BytesIO(content)).pages]
    except (pypdf.errors.PyPdfError, ValueError, KeyError) as exc:
        raise UpstreamError("The FAA list of colleges is not a readable PDF") from exc
    revised = _REVISED.search("".join(text for _, _, text in pages[0])) if pages else None
    rows: list[dict[str, list[tuple[float, str]]]] = []
    tables: list[tuple[tuple[list[float], float], list[tuple[float, float, str]]]] = []
    for pieces in pages:
        # A page where the table goes on can lack the headings.
        if found := _heading(pieces) or (tables and (tables[0][0][0], 10_000.0)):
            tables.append((found, pieces))
    if not tables:
        raise UpstreamError("The FAA list of colleges has a new layout that this reader lacks")
    starts = _columns(
        tables[0][0][0],
        [(x, y, text) for (_, top), pieces in tables for x, y, text in pieces if y < top - 1],
    )
    for (_, top), pieces in tables:
        last = len(_COLUMNS)
        for x, y, text in pieces:
            # The heading has a second line, and the day of the list stands at the foot.
            if abs(y - top) < 2 or y < 40 or (top - 16 < y < top and x >= starts[4]):
                continue
            if not text.strip():
                if rows and last < len(_COLUMNS):
                    rows[-1][_COLUMNS[last]].append((y, text))
                continue
            at = sum(x >= start for start in starts) - 1
            if at < 0:
                continue
            # The file goes through a row cell by cell, so a step back to the name is a new row.
            if at == 0 and last != 0:
                rows.append({name: [] for name in _COLUMNS})
            if rows:
                rows[-1][_COLUMNS[at]].append((y, text))
                last = at
    colleges = tuple(_colleges(rows))
    if len(colleges) < 10:
        raise UpstreamError("The FAA list of colleges has a new layout that this reader lacks")
    return PilotList(_day(revised[1]) if revised else None, colleges)


def _day(text: str) -> str:
    return datetime.strptime(text, "%m/%d/%Y").date().isoformat()


def _joined(cell: list[tuple[float, str]]) -> list[str]:
    """The paragraphs of a cell. A blank line, seen as a gap, parts them."""
    lines: list[tuple[float, str]] = []
    for y, text in cell:
        if lines and abs(lines[-1][0] - y) < 2:
            lines[-1] = (lines[-1][0], lines[-1][1] + text)
        else:
            lines.append((y, text))
    out: list[str] = []
    before = None
    for y, text in lines:
        words = " ".join(text.split())
        if not words:
            continue
        if before is not None and 0 < before - y < 18:
            out[-1] = f"{out[-1]}{'' if out[-1].endswith('-') else ' '}{words}"
        else:
            out.append(words)
        before = y
    return out


_PLACE = re.compile(
    rf"([^,]+), *({'|'.join(sorted(US_STATES, key=len, reverse=True))}|[A-Z]{{2}})\b\.?",
    re.IGNORECASE,
)


def _colleges(rows: list[dict[str, list[tuple[float, str]]]]) -> list[PilotCollege]:
    out: list[PilotCollege] = []
    waiting: list[tuple[str, str]] = []
    for row in rows:
        name = " ".join(_joined(row["name"])).replace(", continued.", "")
        places = [
            (city.strip(), US_STATES.get(state.lower(), state.upper()))
            for city, state in _PLACE.findall(" ".join(_joined(row["location"])))
        ]
        # Where a row starts on a new page, its place can stand at the foot of the page before.
        places, waiting = places or waiting, places[1:]
        if not name or not places or places[0][1] not in US_STATES.values():
            continue
        # A line without a gap between its columns has the subject beside the degree.
        cells = _joined(row["major"]) or _joined(row["degree"])
        subjects = [text for cell in cells if (text := _DAY.sub("", cell).strip())]
        if out and (out[-1].name, out[-1].state) == (name, places[0][1]):
            subjects = [*out.pop().subjects, *subjects]
        out.append(PilotCollege(name, places[0][0], places[0][1], tuple(dict.fromkeys(subjects))))
    return out


_SMALL_WORDS = frozenset({"the", "of", "at", "in", "and", "a", "for", "campus", "main"})
_SAME_WORDS = {"saint": "st", "mt": "mount"}


def _words(name: str) -> tuple[str, ...]:
    words = re.findall(r"[a-z0-9]+", name.casefold().replace("\u2019", "").replace("'", ""))
    return tuple(_SAME_WORDS.get(word, word) for word in words if word not in _SMALL_WORDS)


def _fits(listed: tuple[str, ...], official: tuple[str, ...]) -> bool:
    """The official name can add words. The list can add a school, a branch or a town around it."""
    if len(official) < 2:
        return False
    return {*listed} <= {*official} or f" {' '.join(official)} " in f" {' '.join(listed)} "


def match(
    colleges: Sequence[PilotCollege], directory: Iterable[Mapping[str, Any]]
) -> tuple[dict[str, PilotCollege], list[PilotCollege]]:
    """Give each college of the list its federal ID, and name those without a sure one.

    The list has no ID, so the name and the state decide. Where several fit,
    the closest name wins, then the one in the same city.
    """
    by_state: dict[str, list[tuple[tuple[str, ...], str, str]]] = {}
    for row in directory:
        words = _words(str(row.get("inst_name") or ""))
        city = str(row.get("city") or "").casefold()
        by_state.setdefault(str(row.get("state_abbr")), []).append(
            (words, city, str(row["unitid"]))
        )
    found: dict[str, PilotCollege] = {}
    missing: list[PilotCollege] = []
    for college in colleges:
        asked = _words(college.name)
        ranked = sorted(
            (len({*asked} ^ {*words}), city != college.city.casefold(), unit)
            for words, city, unit in by_state.get(college.state, ())
            if _fits(asked, words)
        )
        if ranked and (len(ranked) == 1 or ranked[0][:2] < ranked[1][:2]):
            found[ranked[0][2]] = college
        else:
            missing.append(college)
    return found, missing


class PilotDegrees:
    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()

    async def read(self) -> PilotList:
        async def build() -> PilotList:
            found = await read_file(
                self._http,
                self._settings,
                provider=HOST,
                url=URL,
                allowed_hosts=(HOST,),
                max_bytes=_MAX_BYTES,
                timeout_seconds=60.0,
            )
            return await asyncio.to_thread(read_list, found.content)

        return await self._memory.remember("list", build)
