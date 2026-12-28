"""One search over the license lists that states post for a trade.

Each state posts its list in its own form: a table with an API, a text file, a web page or a public
Power BI report. Each list is small, so it is read whole once a day and searched here. Most lists
also hold the licenses of single workers. Those rows are left out, and so are contact persons and
e-mail addresses. ``asbestos_contractors`` and ``pest_control_licenses`` hold the readers.
"""

from __future__ import annotations

import csv
import io
import re
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Any, Literal, Self, cast

from bs4 import Tag
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.banks import US_STATES
from pergamon.company_names import CANDIDATE_NOTE, MATCHES, NameMatch, WantedName, name_words
from pergamon.contracts import AdapterResult, Page
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_errors
from pergamon.primitives import Organization
from pergamon.prospect_identity import phone
from pergamon.providers.bulk_files import Memory

_TIMEOUT_SECONDS = 60.0
_MOST_ROWS = 50_000
Facts = dict[str, JsonValue]
STATE_NAMES = {code: name.title() for name, code in US_STATES.items()}


class LicenseFilters(BaseModel, extra="forbid", str_strip_whitespace=True):
    """Where, which number and when. Every trade shares these."""

    state: str | list[str] | None = Field(
        default=None,
        description="State that gave the license, or a list. Leave it out for every state read.",
    )
    license_number: str | None = Field(
        default=None,
        min_length=1,
        max_length=40,
        description="License number, or another number that the state shows with it.",
    )
    city: str | None = Field(default=None, min_length=2, max_length=60)
    county: str | None = Field(default=None, min_length=2, max_length=60)
    issued_from: date | None = Field(
        default=None, description="First licensed on or after this day. Not every state says when."
    )
    expires_to: date | None = Field(
        default=None, description="Runs out on or before this day, for renewals that are due."
    )
    limit: int = Field(default=20, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=50_000)

    @field_validator("state")
    @classmethod
    def check_state(cls, value: str | list[str] | None) -> list[str] | None:
        if value is None:
            return None
        codes = []
        for one in [value] if isinstance(value, str) else value:
            plain = " ".join(one.split()).lower()
            code = US_STATES.get(plain, plain.upper())
            if code not in STATE_NAMES:
                raise ValueError(f"{one} is not a US state")
            codes.append(code)
        if not codes:
            raise ValueError("Name a state or leave state out")
        return list(dict.fromkeys(codes))

    @model_validator(mode="after")
    def check_words(self) -> Self:
        for label in ("license_number", "city", "county"):
            text = getattr(self, label)
            if text and not re.search(r"[^\W_]", text):
                raise ValueError(f"{label} needs a letter or a digit")
        return self


class LicenseSearch(LicenseFilters, extra="forbid", str_strip_whitespace=True):
    """Options of one search."""

    company_name: str | None = Field(
        default=None, min_length=2, max_length=120, description="Name or trade name."
    )
    active_only: bool = False

    @model_validator(mode="after")
    def check_name(self) -> Self:
        if self.company_name and not name_words(self.company_name):
            raise ValueError("The company name has no letters or digits")
        return self


@dataclass(frozen=True, slots=True)
class Read:
    """The rows of one list. Each has ``company_name`` and mostly ``license_number``."""

    rows: list[Facts]
    dated: str | None  # The day the publisher last changed the list.


@dataclass(frozen=True, slots=True)
class LicenseList:
    state: str
    agency: str
    page: str
    read: Callable[[Publishers], Awaitable[Read]]
    note: str = ""
    # The list has a column for the status, so a blank one is not known.
    gives_status: bool = False


@dataclass(frozen=True, slots=True)
class Trade:
    """What one operation answers. ``rows`` names the list of companies in the answer."""

    provider: str
    name: str
    rows: str
    lists: tuple[LicenseList, ...]
    industry: str
    identifier: str
    # Lists that were looked for and are not open. Each was checked in December 2026.
    closed: Mapping[str, str]


# Helpers of the readers


def clean_text(value: Any) -> str:
    text = " ".join(str(value if value is not None else "").replace("\u200b", "").split())
    return "" if text.casefold() in ("na", "n/a", "null", "-") else text


def iso_day(value: Any) -> str | None:
    """An ISO day from 12/31/2027, 12-31-2027 or 2027-12-31T00:00:00."""
    text = clean_text(value)
    if not text:
        return None
    if found := re.match(r"(\d{4})-(\d\d)-(\d\d)", text):
        year, month, number = map(int, found.groups())
    elif found := re.fullmatch(r"(\d{1,2})[/-](\d{1,2})[/-](\d{4})", text):
        month, number, year = map(int, found.groups())
    else:
        raise UpstreamError("A license list has a date in another form now")
    try:
        return date(year, month, number).isoformat()
    except ValueError as exc:
        raise UpstreamError("A license list has a date that does not exist") from exc


def phone_number(value: Any) -> str:
    digits = phone(clean_text(value)) or ""
    return f"{digits[:3]}-{digits[3:6]}-{digits[6:]}" if len(digits) == 10 else ""


def zip5(value: Any) -> str:
    text = clean_text(value)
    digits = re.sub(r"\D", "", text)
    if len(digits) == 4:  # A table of numbers drops the first zero.
        return f"0{digits}"
    return digits[:5] if len(digits) >= 5 else text


def given(**values: JsonValue) -> Facts:
    return {name: value for name, value in values.items() if value not in (None, "", [])}


def split_name(name: str) -> tuple[str, str]:
    """The company and its trade name from ``Oak LLC Dba Birch``."""
    whole, _, other = clean_text(name).partition(" Dba ")
    if not other:
        parts = re.split(r"(?i)\s+(?:d/?b/?a)[:.]?\s+", whole, maxsplit=1)
        whole, other = parts[0], parts[1] if len(parts) > 1 else ""
    return whole.strip(" ,"), other.strip()


def table(text: str, delimiter: str, needs: Iterable[str], source: str) -> list[dict[str, str]]:
    # Tab files are not quoted, so one stray quote in a name would swallow the lines after it.
    quoting: Literal[0, 3] = csv.QUOTE_NONE if delimiter == "\t" else csv.QUOTE_MINIMAL
    lines = csv.reader(
        io.StringIO(text), delimiter=delimiter, skipinitialspace=True, quoting=quoting
    )
    head = [name.strip().lstrip("\ufeff") for name in next(lines, [])]
    if missing := set(needs) - set(head):
        raise UpstreamError(f"{source} no longer has the column {sorted(missing)[0]}")
    return [dict(zip(head, map(clean_text, line), strict=False)) for line in lines if len(line) > 1]


def cell_lines(cell: Tag) -> list[str]:
    """The lines of a table cell, where <br> ends a line."""
    for end in cell.find_all("br"):
        end.replace_with("\n")
    return [line for part in cell.get_text().split("\n") if (line := clean_text(part))]


def changed(result: HttpResult) -> str | None:
    """The day of a file, from its Last-Modified header."""
    try:
        stamp = datetime.strptime(result.header("last-modified") or "", "%a, %d %b %Y %H:%M:%S GMT")
    except ValueError:
        return None
    return stamp.date().isoformat()


class Publishers:
    """The requests that the readers send."""

    def __init__(self, http: HttpGateway, provider: str) -> None:
        self.http = http
        self.provider = provider

    async def get(self, url: str, *hosts: str, **more: Any) -> HttpResult:
        host = url.split("/")[2]
        result = await self.http.get(
            url, allowed_hosts=(host, *hosts), timeout_seconds=_TIMEOUT_SECONDS, **more
        )
        ensure_success(result, provider=self.provider)
        return result

    async def ask(self, url: str, body: JsonValue, **more: Any) -> HttpResult:
        host = url.split("/")[2]
        result = await self.http.post_json(
            url, allowed_hosts=(host,), json_body=body, timeout_seconds=_TIMEOUT_SECONDS, **more
        )
        ensure_success(result, provider=self.provider)
        return result

    async def socrata(self, host: str, name: str, needs: Sequence[str]) -> list[dict[str, Any]]:
        result = await self.get(
            f"https://{host}/resource/{name}.json",
            params={"$select": ",".join(needs), "$order": ":id", "$limit": _MOST_ROWS},
        )
        rows = cast(Any, result.json())
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise UpstreamError(f"{host} did not send the expected licenses")
        if len(rows) == _MOST_ROWS:
            raise UpstreamError(f"{host} has more licenses than one read holds")
        return rows


# The search


def _status(row: Facts, today: str, gives_status: bool) -> str:
    """Active, or what ended it. A license whose last day has passed is not active.

    A last day alone shows an active license only in a list that has no status to give.
    """
    stated = str(row.get("status_stated") or "")
    if stated and stated.casefold() not in ("active", "current"):
        return stated
    expires = row.get("expiration_date")
    if expires and str(expires) < today:
        return "Expired"
    return "Active" if stated or (expires and not gives_status) else "Unknown"


def _plain(text: Any) -> str:
    plain = " ".join(re.sub(r"[^a-z0-9]+", " ", str(text or "").casefold()).split())
    return re.sub(r"^(?:saint|ste?) ", "st ", re.sub(r" county$", "", plain))


def _numbers(row: Facts, exact: bool) -> set[str]:
    """The numbers of a license, without marks and leading zeros. ``exact`` takes only the first."""
    whole = "" if exact else str(row.get("secondary_id") or "")
    given = (str(row.get("license_number") or ""), whole, whole.rpartition(" ")[2])
    return {bare for one in given if (bare := _number(one))}


def _number(text: str) -> str:
    plain = re.sub(r"[\W_]+", "", text).upper()
    return plain.lstrip("0") or plain[:1]


def _nearest(
    asked: str, plain: str, held: set[str], kind: str, exact: bool
) -> tuple[set[str], str]:
    """The value that was asked for, or where none is the same every one that holds it.

    With it comes a sentence that tells what is left out or only near. ``exact`` takes no other.
    """
    longer = {one for one in held if plain and plain in one and one != plain}
    if plain in held or exact:
        why = ", because one is exactly the same" if plain in held else ""
        told = f"{len(longer):,} longer {kind}s hold {asked} and are left out{why}."
        return {plain}, told if longer else ""
    return longer, f"No {kind} is exactly {asked}. These only hold it." if longer else ""


class LicenseLists:
    """The search over every list of one trade."""

    def __init__(self, http: HttpGateway, trade: Trade) -> None:
        self._trade = trade
        self._publishers = Publishers(http, trade.provider)
        self._memory = Memory()

    async def _read(self, one: LicenseList) -> Read:
        async def build() -> Read:
            found = await one.read(self._publishers)
            if not found.rows or any(not row.get("company_name") for row in found.rows):
                raise UpstreamError(
                    f"{STATE_NAMES[one.state]} did not send its {self._trade.name} licenses"
                )
            return found

        return await self._memory.remember(one.state, build)

    async def search(
        self, options: LicenseSearch, words: str | None = None, *, exact: bool = False
    ) -> AdapterResult:
        """``words`` have to be in the kinds of work of a license.

        With ``exact`` a longer city name or license number never fits, a second number is not
        compared, and the rows are in the order of the names whatever their status.
        """
        have = {one.state: one for one in self._trade.lists}
        states = cast(list[str], options.state) or [*have]
        missing: dict[str, str] = {}
        read: list[tuple[LicenseList, Read]] = []
        errors: dict[str, PergamonError] = {}
        for state in states:
            if state not in have:
                missing[state] = self._trade.closed.get(
                    state,
                    f"No open list of {self._trade.name} licenses in {STATE_NAMES[state]} is read "
                    "here. Ask the state's licensing office.",
                )
                continue
            try:
                read.append((have[state], await self._read(have[state])))
            except PergamonError as exc:
                missing[state] = f"{STATE_NAMES[state]} did not answer. {exc.message}"
                errors[state] = exc
                note_errors([exc])
        if errors and not read:
            raise next(iter(errors.values()))
        if not options.state:
            missing |= self._trade.closed

        wanted = WantedName(options.company_name) if options.company_name else None
        today = datetime.now(UTC).date().isoformat()
        rows = [
            {
                "licensing_state": one.state,
                **row,
                "status": _status(row, today, one.gives_status),
                "agency": one.agency,
                "source_url": one.page,
            }
            for one, listed in read
            for row in listed.rows
        ]
        cities = numbers = None
        near = ["", ""]
        if asked := options.city:
            every = {_plain(row.get("city")) for row in rows}
            cities, near[0] = _nearest(asked, _plain(asked), every, "city name", exact)
        if asked := options.license_number:
            every = set().union(*(_numbers(row, exact) for row in rows))
            numbers, near[1] = _nearest(asked, _number(asked), every, "number", exact)

        def fits(row: Facts) -> bool:
            if cities is not None and _plain(row.get("city")) not in cities:
                return False
            if numbers is not None and not numbers & _numbers(row, exact):
                return False
            if options.county and _plain(options.county) != _plain(row.get("county")):
                return False
            if words:
                held = _plain(" ".join(map(str, cast(list[JsonValue], row.get("work") or []))))
                if not all(word in held for word in _plain(words).split()):
                    return False
            issued, last = str(row.get("issued_on") or ""), str(row.get("expiration_date") or "")
            if options.issued_from and issued < options.issued_from.isoformat():
                return False
            return not options.expires_to or "" < last <= options.expires_to.isoformat()

        found: list[Facts] = []
        ended = unknown = 0
        for row in rows:
            names = [str(row[key]) for key in ("company_name", "doing_business_as") if key in row]
            match = wanted.match(*names) if wanted else None
            if (wanted and not match) or not fits(row):
                continue
            ended += row["status"] != "Active"
            unknown += row["status"] == "Unknown"
            if row["status"] == "Active" or not options.active_only:
                found.append(row | ({"name_match": match} if match else {}))
        found.sort(
            key=lambda row: (
                MATCHES.index(cast(NameMatch, row["name_match"])) if wanted else 0,
                not exact and row["status"] != "Active",
                str(row["company_name"]).casefold(),
                str(row["licensing_state"]),
                str(row.get("license_number")),
            )
        )
        page = found[options.offset : options.offset + options.limit]
        end = options.offset + len(page)
        total = len(found) if read else None
        told: Facts = {state: error.message for state, error in errors.items()}
        return AdapterResult(
            data={
                self._trade.rows: cast(JsonValue, page),
                "count": len(page),
                "total": total,
                "not_active_left_out" if options.active_only else "not_active_in_total": ended,
                "states_queried": cast(JsonValue, states),
                "lists_read": {
                    one.state: given(agency=one.agency, updated=held.dated, rows=len(held.rows))
                    for one, held in read
                },
                "not_searched": cast(JsonValue, missing),
                **({"state_errors": told} if told else {}),
                "note": self._note(options, words, read, page, ended, unknown, near, by_name=exact),
            },
            primitives=[self._organization(row) for row in page],
            source_urls=[one.page for one, _ in read],
            page=Page(total=total, next_cursor=str(end) if end < len(found) and page else None),
            license="State records. Each state sets its own terms",
            attribution="; ".join(one.agency for one, _ in read) or "State licensing offices",
            partial=bool(errors),
        )

    @staticmethod
    def _note(
        options: LicenseSearch,
        words: str | None,
        read: Sequence[tuple[LicenseList, Read]],
        page: Sequence[Facts],
        ended: int,
        unknown: int,
        near: Sequence[str],
        *,
        by_name: bool = False,
    ) -> str:
        if not read:
            return "No list could be searched. See not_searched, and do not read this as a no."
        parts = []
        if not page:
            parts.append(
                "No license fits in the lists that were read. That is no proof that a company has "
                "none, as it can stand under another name."
            )
        if ended:
            parts.append(
                f"{ended:,} more that fit are not known to be active. Set active_only to false "
                "for them."
                if options.active_only
                else f"{ended:,} of those that fit are not known to be active"
                + ("." if by_name else " and stand last.")
            )
        if unknown:
            parts.append(
                f"status is Unknown for {unknown:,} of them, as the state does not say whether "
                "they are active."
            )
        parts += filter(None, near)
        parts.append(
            "status is Active when the state calls the license active and the last day has not "
            "passed. In a list without a status the last day alone decides. Licenses of single "
            "workers are left out."
        )
        for asked, column, lacks in (
            (options.city, "city", "gives no city"),
            (options.county, "county", "gives no county"),
            (words, "work", "does not name the kind of work"),
            (options.issued_from, "issued_on", "does not say when a license was first given"),
        ):
            without = [
                STATE_NAMES[one.state]
                for one, listed in read
                if asked and not any(column in row for row in listed.rows)
            ]
            parts += [f"{state} {lacks}, so none of its rows can fit." for state in without]
        parts += [one.note for one, _ in read if one.note]
        if options.company_name:
            parts.append(CANDIDATE_NOTE)
        return " ".join(parts)

    def _organization(self, row: Mapping[str, JsonValue]) -> Organization:
        number = str(row.get("license_number") or row.get("secondary_id") or row["company_name"])
        place = ", ".join(str(row[key]) for key in ("city", "state") if row.get(key))
        code = str(row["licensing_state"])
        name = str(row["company_name"])
        return Organization(
            id=f"{self._trade.provider}:{code}:{number}",
            provider=self._trade.provider,
            title=name,
            name=name,
            industry=self._trade.industry,
            location=place or None,
            url=str(row["source_url"]),
            summary=f"{row['license_type']} {number}, {row['status']}, {STATE_NAMES[code]}.",
            identifiers={self._trade.identifier: f"{code}:{number}"}
            if row.get("license_number")
            else {},
            attributes={**row},
        )
