"""The private funds of one investment adviser, from the PDF of its Form ADV.

Only this report says what kind of fund an adviser runs. It shows each answer as the picture of a
round button, so the button that differs from the rest of its question is the answer. The report
draws every page on top of the pages before it, so only what a page shows is read.
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import pairwise
from pathlib import Path
from typing import Any, Literal, NamedTuple

from pydantic import JsonValue
from pypdf import PdfReader
from pypdf.errors import PyPdfError

from pergamon.errors import UpstreamError
from pergamon.form_adv_lists import Adviser, Facts

FundType = Literal[
    "private_equity", "venture_capital", "hedge", "real_estate", "securitized", "liquidity", "other"
]
# A type that the report does not show clearly is None.
FundTypes = list[tuple[FundType | None, int, int]]
_KEPT_FILE = "adviser_fund_types.json"
# The seven buttons of question 10 in the order of the form.
FUND_TYPES: tuple[tuple[str, FundType], ...] = (
    ("hedge fund", "hedge"),
    ("liquidity fund", "liquidity"),
    ("private equity fund", "private_equity"),
    ("real estate fund", "real_estate"),
    ("securitized asset fund", "securitized"),
    ("venture capital fund", "venture_capital"),
    ("Other", "other"),
)


class PrivateFund(NamedTuple):
    fund_id: str
    name: str
    fund_type: FundType | None
    organized_in: str
    gross_assets: int | None
    least_investment: int | None
    owners: int | None

    def facts(self) -> Facts:
        found: Facts = {
            "name": self.name,
            "fund_id": self.fund_id,
            "fund_type": self.fund_type,
            "organized_in": self.organized_in,
            "gross_assets_usd": self.gross_assets,
            "least_investment_usd": self.least_investment,
            "owners": self.owners,
        }
        return {key: value for key, value in found.items() if value not in (None, "")}


@dataclass(frozen=True, slots=True)
class Report:
    funds: tuple[PrivateFund, ...]
    crd: str

    def by_type(self) -> FundTypes:
        """Each type with its funds and gross assets, the largest first."""
        held: dict[FundType | None, list[int]] = {}
        for fund in self.funds:
            held.setdefault(fund.fund_type, []).append(fund.gross_assets or 0)
        return sorted(
            ((kind, len(money), sum(money)) for kind, money in held.items()),
            key=lambda row: (-row[2], -row[1], str(row[0])),
        )


_PLACED = re.compile(
    rb"(?P<y>-?[\d.]+)\s+Td\b"
    rb"|\((?P<text>(?:\\.|[^\\()])*)\)\s*Tj\b"
    rb"|(?P<name>/[\w.#-]+)\s+Do\b",
    re.DOTALL,
)
# A window on the page, the place of the canvas behind it, and the name of the canvas.
_WINDOW = re.compile(
    rb"[\d.]+ (?P<low>-?[\d.]+) [\d.]+ (?P<height>[\d.]+) re\s+W n\s+"
    rb"[\d.]+ 0\.0+ 0\.0+ (?P<scale>[\d.]+) -?[\d.]+ (?P<shift>-?[\d.]+)\s+cm\s+"
    rb"(?P<name>/[\w.#-]+)\s+Do\b"
)
_ESCAPE = re.compile(rb"\\([0-7]{1,3}|\r\n|.)", re.DOTALL)
_ESCAPES = {b"n": b"\n", b"r": b"\r", b"t": b"\t", b"b": b"", b"f": b"", b"\n": b"", b"\r\n": b""}
_BUTTON = "\0"
_FUND_ID = re.compile(r"\b805-\d{6,12}\b")


def _unescaped(text: bytes) -> str:
    def one(match: re.Match[bytes]) -> bytes:
        code = match[1]
        if code[:1].isdigit():
            return bytes([int(code, 8) & 255])
        return _ESCAPES.get(code, code)

    return _ESCAPE.sub(one, text).decode("cp1252", errors="replace")


def _pictures(resources: Any, found: dict[str, str]) -> None:
    for name, value in ((resources or {}).get("/XObject") or {}).items():
        item = value.get_object()
        if item.get("/Subtype") == "/Image":
            found[str(name)] = hashlib.sha1(item._data, usedforsecurity=False).hexdigest()[:10]


def _shown(page: Any) -> Iterator[str]:
    """What one page shows, in order. A button is its picture's hash after a zero byte."""
    drawn = page["/Resources"].get("/XObject") or {}
    contents = page.get_contents()
    windows = list(_WINDOW.finditer(contents.get_data())) if contents is not None else []
    if not windows or len(windows) != len(drawn):
        raise UpstreamError("The adviser's report has a layout that could not be read")
    for window in windows:
        form = drawn[window["name"].decode("latin-1")].get_object()
        pictures: dict[str, str] = {}
        _pictures(form.get("/Resources"), pictures)
        scale, shift, low = (float(window[part]) for part in ("scale", "shift", "low"))
        bottom, top = ((edge - shift) / scale for edge in (low, low + float(window["height"])))
        here = 0.0
        for part in _PLACED.finditer(form.get_data()):
            if part["y"] is not None:
                here = float(part["y"])
            elif part["name"] is not None:
                # A page carries only the pictures that it shows.
                if picture := pictures.get(part["name"].decode("latin-1")):
                    yield _BUTTON + picture
            elif bottom <= here < top and (text := " ".join(_unescaped(part["text"]).split())):
                yield text


def _money(tokens: list[str], start: int, stop: int) -> int | None:
    for token in tokens[start:stop]:
        if match := re.fullmatch(r"\$ ?([\d,]+)", token):
            return int(match[1].replace(",", ""))
    return None


def _find(tokens: list[str], text: str, start: int, stop: int) -> int:
    return next((at for at in range(start, stop) if tokens[at].startswith(text)), -1)


def _fund_type(tokens: list[str], start: int, stop: int) -> FundType | None:
    """The one button of the seven that looks different."""
    buttons: list[tuple[str, FundType]] = []
    for at in range(start, min(stop, len(tokens)) - 1):
        label, kind = FUND_TYPES[len(buttons)]
        if tokens[at].startswith(_BUTTON) and tokens[at + 1] == label:
            buttons.append((tokens[at], kind))
            if len(buttons) == len(FUND_TYPES):
                break
    looks = Counter(picture for picture, _ in buttons)
    if len(buttons) != len(FUND_TYPES) or sorted(looks.values()) != [1, len(FUND_TYPES) - 1]:
        return None
    return next(kind for picture, kind in buttons if looks[picture] == 1)


def _fund(tokens: list[str]) -> PrivateFund:
    """One fund, from the words of its name to the next fund."""
    end = len(tokens)
    given = _find(tokens, "(b)", 0, end)
    number = next((at for at in range(end) if _FUND_ID.search(tokens[at])), -1)
    kind_at = _find(tokens, "What type of fund", 0, end)
    if min(given, number, kind_at) < 0 or number > kind_at:
        raise UpstreamError("The adviser's report lists a fund that could not be read")
    match = _FUND_ID.search(tokens[number])
    assets_at = _find(tokens, "Current gross asset value", kind_at, end)
    least_at = _find(tokens, "Minimum investment commitment", kind_at, end)
    owners_at = _find(tokens, "Approximate number of the", kind_at, end)
    if min(assets_at, least_at, owners_at) < 0:
        raise UpstreamError("The adviser's report lists a fund without its size")
    where = [
        token
        for token in tokens[number + 1 : _find(tokens, "3.", number, kind_at)]
        if not token.startswith(_BUTTON)
        and not re.match(
            r"(?:\d\.|\(|Under the laws|private fund|organized|State|Country|:)", token
        )
    ]
    owners = next(
        (
            token.replace(",", "")
            for token in tokens[owners_at : owners_at + 8]
            if re.fullmatch(r"\d[\d,]*", token)
        ),
        None,
    )
    named = [token for token in tokens[:given] if token.strip(": ")]
    return PrivateFund(
        fund_id=match[0] if match else "",
        name=" ".join(named),
        fund_type=_fund_type(tokens, kind_at, assets_at),
        organized_in=", ".join(where),
        gross_assets=_money(tokens, assets_at, least_at),
        least_investment=_money(tokens, least_at, owners_at),
        owners=int(owners) if owners else None,
    )


def parse_report(content: bytes) -> Report:
    logging.getLogger("pypdf").setLevel(logging.ERROR)
    try:
        reader = PdfReader(io.BytesIO(content))
        tokens = [token for page in reader.pages for token in _shown(page)]
    except (PyPdfError, KeyError, ValueError, TypeError, AttributeError) as exc:
        raise UpstreamError("The adviser's report could not be read") from exc
    text = " ".join(token for token in tokens if not token.startswith(_BUTTON))
    crd = re.search(r"CRD Number: ?(\d+)", text)
    if crd is None:
        raise UpstreamError("The SEC sent something else than the report of an adviser")
    # "Name of the private fund:" is one line or three, as links are drawn on their own.
    starts = []
    for at in range(len(tokens)):
        if not tokens[at].startswith("Name of the"):
            continue
        words, end = tokens[at], at + 1
        while end < len(tokens) and ":" not in words and end < at + 4:
            words, end = f"{words} {tokens[end]}", end + 1
        if words.replace(" :", ":") == "Name of the private fund:":
            starts.append(end)
    funds: dict[str, PrivateFund] = {}
    for start, stop in pairwise([*starts, len(tokens)]):
        # Funds that another adviser reports are listed too, by name and number alone.
        if _find(tokens, "What type of fund", start, stop) < 0:
            continue
        fund = _fund(tokens[start:stop])
        funds.setdefault(fund.fund_id, fund)
    asked = sum(token.startswith("What type of fund") for token in tokens)
    if asked != len(funds):
        raise UpstreamError(
            f"The report describes {asked} funds and only {len(funds)} of them could be read"
        )
    return Report(tuple(funds.values()), crd[1])


def type_rows(kinds: FundTypes) -> JsonValue:
    return [
        {"fund_type": kind or "not readable", "funds": count, "gross_assets_usd": money}
        for kind, count, money in kinds
    ]


class KnownTypes:
    """The fund types of each report that was read, kept until the adviser files again.

    A report changes about once a year. The totals of thousands of reports fit in a small file, so
    a list of every private equity firm needs its two hundred reports only once.
    """

    def __init__(self, folder: Path | None) -> None:
        self._path = folder / _KEPT_FILE if folder else None
        self._held: dict[str, FundTypes] = {}
        self._changed = False
        if self._path is None or not self._path.is_file():
            return
        try:
            for key, rows in json.loads(self._path.read_text(encoding="utf-8")).items():
                self._held[str(key)] = [
                    (kind, int(funds), int(money)) for kind, funds, money in rows
                ]
        except (OSError, ValueError, TypeError, AttributeError):
            self._held.clear()  # A damaged file is written again.

    @staticmethod
    def _key(row: Adviser) -> str:
        return f"{row.crd} {row.filed}"

    def get(self, row: Adviser) -> FundTypes | None:
        return self._held.get(self._key(row))

    def keep(self, row: Adviser, kinds: FundTypes) -> None:
        for old in [key for key in self._held if key.startswith(f"{row.crd} ")]:
            del self._held[old]
        self._held[self._key(row)] = kinds
        self._changed = True

    def save(self) -> None:
        if self._path is None or not self._changed:
            return
        partial = self._path.with_suffix(".partial")
        try:
            self._path.parent.mkdir(parents=True, exist_ok=True)
            dated = {key: kinds for key, kinds in self._held.items() if not key.endswith(" ")}
            partial.write_text(json.dumps(dated), encoding="utf-8")
            partial.replace(self._path)
            self._changed = False
        except OSError:
            logging.getLogger(__name__).warning("The fund types could not be kept on disk")
