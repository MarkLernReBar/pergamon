"""Annual revenue of every company that reports to the SEC, from its frames files.

A frames file holds one accounting label for one calendar year, with the last filed figure of each
company. The SEC places a fiscal year in the calendar year that holds most of it, so each row keeps
its own period. A file leaves out figures for segments. It does hold parents beside their
subsidiaries, and those can report one and the same figure.
"""

from __future__ import annotations

import re
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import date

from pergamon.errors import UpstreamError

FRAMES_ROOT = "https://data.sec.gov/api/xbrl/frames/us-gaap"
# Sales with excise and other taxes that the company passes on, as brewers report them first.
_WITH_TAXES = "RevenueFromContractWithCustomerIncludingAssessedTax"
REVENUE_LABELS = (
    "RevenueFromContractWithCustomerExcludingAssessedTax",
    "Revenues",
    _WITH_TAXES,
    "SalesRevenueNet",
)
# Two labels can end one fiscal year on days that differ a little.
_SAME_END_DAYS = 10
# Small companies can report the same round figure by chance.
_ONE_BUSINESS_FROM = 1_000_000


def revenue_rank(label: str, value: float) -> tuple[bool, float]:
    """Which of several figures for one year is the revenue of the company. The highest one is.

    Sales under contracts can be a part of the total, which is then larger. Sales with taxes are
    larger too, but count only when there is nothing else.
    """
    return label != _WITH_TAXES, value


def full_year(start: str, end: str) -> bool:
    """Whether the days make a fiscal year of 52 or 53 weeks or twelve months."""
    return 350 <= (date.fromisoformat(end) - date.fromisoformat(start)).days <= 380


@dataclass(frozen=True, slots=True)
class RevenueRow:
    cik: str
    name: str
    place: str | None
    revenue: int | float
    period_start: str
    period_end: str
    label: str
    accession: str
    tickers: tuple[str, ...] = ()
    listed_as: tuple[str, ...] = ()
    other_figures: tuple[tuple[str, int | float], ...] = ()
    same_figure: tuple[str, ...] = ()

    @property
    def state(self) -> str | None:
        found = re.fullmatch(r"US-([A-Z]{2})", self.place or "")
        return found[1] if found else None

    @property
    def filing_url(self) -> str:
        return (
            f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/"
            f"{self.accession.replace('-', '')}/{self.accession}-index.htm"
        )

    @property
    def business(self) -> tuple[object, ...]:
        """The same for a parent and the subsidiary that files with it."""
        joined = self.revenue >= _ONE_BUSINESS_FROM
        return (self.revenue, self.period_end) if joined else (self.cik,)


@dataclass(frozen=True, slots=True)
class Frame:
    label: str
    rows: tuple[RevenueRow, ...]
    part_year: Mapping[str, str]
    unread: int


@dataclass(frozen=True, slots=True)
class RevenueYear:
    """One row per company, the largest first and the listed one of a business before the rest."""

    rows: tuple[RevenueRow, ...]
    labels: tuple[str, ...]
    part_year: Mapping[str, str]
    unread: int


def parse_frame(payload: object, *, label: str, year: int) -> Frame:
    """Read one file. A foreign reply is an error, and rows that cannot be read are counted."""
    reply = payload if isinstance(payload, dict) else {}
    lines = reply.get("data")
    if (
        reply.get("tag") != label
        or reply.get("ccp") != f"CY{year}"
        or reply.get("uom") != "USD"
        or not isinstance(lines, list)
    ):
        raise UpstreamError(
            f"The SEC file for {label} in {year} does not look as expected. This is not evidence "
            "that no company reported revenue"
        )
    rows: list[RevenueRow] = []
    part_year: dict[str, str] = {}
    unread = 0
    for line in lines:
        fact = line if isinstance(line, dict) else {}
        cik, value, name = fact.get("cik"), fact.get("val"), fact.get("entityName")
        start, end, accession = str(fact.get("start")), str(fact.get("end")), str(fact.get("accn"))
        try:
            whole = full_year(start, end)
        except ValueError:
            unread += 1
            continue
        if (
            not isinstance(cik, int)
            or isinstance(value, bool)
            or not isinstance(value, int | float)
            or not isinstance(name, str)
            or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", accession)
        ):
            unread += 1
            continue
        number = str(cik).zfill(10)
        if not whole:
            part_year[number] = name  # A new company, or one that moved its year end.
            continue
        place = fact.get("loc")
        rows.append(
            RevenueRow(
                cik=number,
                name=" ".join(name.split()),
                place=place if isinstance(place, str) and place else None,
                revenue=value,
                period_start=start,
                period_end=end,
                label=label,
                accession=accession,
            )
        )
    if unread > len(rows):
        raise UpstreamError(f"Most rows of the SEC file for {label} in {year} cannot be read")
    return Frame(label, tuple(rows), part_year, unread)


def _company(rows: list[RevenueRow]) -> RevenueRow:
    """The revenue of the latest fiscal year, with what the other labels say of that year."""
    latest = date.fromisoformat(max(row.period_end for row in rows))
    rows = [
        row for row in rows if (latest - date.fromisoformat(row.period_end)).days <= _SAME_END_DAYS
    ]
    best = max(rows, key=lambda row: revenue_rank(row.label, row.revenue))
    others = tuple((row.label, row.revenue) for row in rows if row.revenue != best.revenue)
    return replace(best, other_figures=others)


def join_frames(frames: list[Frame], listed: Mapping[str, list[tuple[str, str]]]) -> RevenueYear:
    """Join the files to companies. ``listed`` holds the name and ticker of each by its CIK."""
    held: dict[str, list[RevenueRow]] = defaultdict(list)
    for frame in frames:
        for row in frame.rows:
            held[row.cik].append(row)
    companies = []
    for cik, rows in held.items():
        shares = listed.get(cik, [])
        companies.append(
            replace(
                _company(rows),
                tickers=tuple(ticker for _, ticker in shares),
                listed_as=tuple(dict.fromkeys(title for title, _ in shares)),
            )
        )
    companies.sort(key=lambda row: (-row.revenue, not row.tickers, row.cik))
    businesses: dict[tuple[object, ...], list[RevenueRow]] = defaultdict(list)
    for row in companies:
        businesses[row.business].append(row)
    named = [
        replace(
            row,
            same_figure=tuple(
                f"{one.name} (CIK {one.cik})"
                for one in businesses[row.business]
                if one.cik != row.cik
            ),
        )
        for row in companies
    ]
    part_year = {
        cik: name for frame in frames for cik, name in frame.part_year.items() if cik not in held
    }
    return RevenueYear(
        rows=tuple(named),
        labels=tuple(frame.label for frame in frames),
        part_year=part_year,
        unread=sum(frame.unread for frame in frames),
    )
