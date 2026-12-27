"""Public companies by annual revenue, from the SEC's frames files.

A frames file holds one accounting label for one calendar year and every company that reported it.
The SEC places a fiscal year in the calendar year that holds most of it, so each row keeps its own
period. A file leaves out figures for segments. It does hold parents beside their subsidiaries, and
those can report one and the same figure.
"""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.errors import UpstreamError

FRAMES_ROOT = "https://data.sec.gov/api/xbrl/frames/us-gaap"
FRAME_BYTES = 30_000_000


class SECRevenueScreenOptions(BaseModel, extra="forbid"):
    min_revenue_usd: int | None = Field(
        default=None, ge=0, description="Lowest annual revenue in US dollars, such as 2000000000."
    )
    max_revenue_usd: int | None = Field(
        default=None, ge=0, description="Highest annual revenue in US dollars."
    )
    year: int | None = Field(
        default=None,
        ge=2009,
        le=2100,
        description=(
            "Calendar year that holds most of the fiscal year. Default is last year, or the year "
            "before it until July, when most annual reports are in."
        ),
    )
    state: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z]{2}$",
        description="Two letters of the US state in the company's SEC record, such as OH.",
    )
    listed_only: bool = Field(
        default=True,
        description=(
            "Keep companies with a ticker. False adds subsidiaries and other firms that report to "
            "the SEC without listed shares."
        ),
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=20_000)

    @model_validator(mode="after")
    def _range(self) -> SECRevenueScreenOptions:
        low, high = self.min_revenue_usd, self.max_revenue_usd
        if low is None and high is None:
            raise ValueError("Give min_revenue_usd, max_revenue_usd or both")
        if low is not None and high is not None and low > high:
            raise ValueError("min_revenue_usd is above max_revenue_usd")
        return self

    def calendar_year(self) -> int:
        today = datetime.now(UTC).date()
        return self.year or today.year - (1 if today.month >= 7 else 2)


@dataclass(slots=True)
class RevenueRow:
    cik: str
    name: str
    place: str | None
    revenue: int | float
    period_start: str
    period_end: str
    label: str
    accession: str
    tickers: list[str] = field(default_factory=list)
    same_figure: list[str] = field(default_factory=list)

    def public(self) -> dict[str, JsonValue]:
        folder = self.accession.replace("-", "")
        row: dict[str, JsonValue] = {
            "company": self.name,
            "cik": self.cik,
            "tickers": list(self.tickers),
            "revenue_usd": self.revenue,
            "period_start": self.period_start,
            "period_end": self.period_end,
            "place": self.place,
            "label": self.label,
            "filing_url": (
                f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/{folder}/"
                f"{self.accession}-index.htm"
            ),
        }
        if self.same_figure:
            row["same_figure_reported_by"] = list(self.same_figure)
        return row


def parse_frame(payload: object, *, label: str, year: int) -> tuple[list[RevenueRow], int]:
    """Rows of one file, and how many could not be read. A foreign reply is an error."""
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
    unread = 0
    for line in lines:
        fact = line if isinstance(line, dict) else {}
        cik, value, name = fact.get("cik"), fact.get("val"), fact.get("entityName")
        start, end, accession = fact.get("start"), fact.get("end"), fact.get("accn")
        try:
            days = (date.fromisoformat(str(end)) - date.fromisoformat(str(start))).days
        except ValueError:
            unread += 1
            continue
        if (
            not isinstance(cik, int)
            or isinstance(value, bool)
            or not isinstance(value, int | float)
            or not isinstance(name, str)
            or not re.fullmatch(r"\d{10}-\d{2}-\d{6}", str(accession))
        ):
            unread += 1
            continue
        if not 350 <= days <= 380:
            continue  # A new company, or one that moved its year end, reported a part of a year.
        place = fact.get("loc")
        rows.append(
            RevenueRow(
                cik=str(cik).zfill(10),
                name=name,
                place=place if isinstance(place, str) and place else None,
                revenue=value,
                period_start=str(start),
                period_end=str(end),
                label=label,
                accession=str(accession),
            )
        )
    if unread > len(rows):
        raise UpstreamError(f"Most rows of the SEC file for {label} in {year} cannot be read")
    return rows, unread


def one_per_company(files: list[list[RevenueRow]]) -> list[RevenueRow]:
    """A company can report part of its revenue under one label and the total under another."""
    best: dict[str, RevenueRow] = {}
    for row in (row for rows in files for row in rows):
        held = best.get(row.cik)
        if held is None or row.revenue > held.revenue:
            best[row.cik] = row
    return list(best.values())


def join_same_figures(rows: list[RevenueRow]) -> list[RevenueRow]:
    """Keep one of the companies that report the same revenue for the same period.

    They are one business: a parent and the subsidiary that files with it. The listed one stays,
    then the one with the lowest CIK. A revenue of zero says nothing.
    """
    groups: dict[tuple[int | float, str], list[RevenueRow]] = defaultdict(list)
    for row in rows:
        groups[(row.revenue, row.period_end)].append(row)
    kept: list[RevenueRow] = []
    for (revenue, _), group in groups.items():
        if len(group) == 1 or revenue == 0:
            kept += group
            continue
        first, *others = sorted(group, key=lambda row: (not row.tickers, row.cik))
        first.same_figure = [f"{row.name} (CIK {row.cik})" for row in others]
        kept.append(first)
    return kept
