"""How popular a website is worldwide, as a band such as the top 10,000, from Chrome page loads.

Google publishes the Chrome UX Report each month. The zakird/crux-top-lists repository on GitHub
copies its top million web addresses into one file a month. The repository states no license.
Google licenses the data itself under CC BY 4.0.

The file gives a band and never a visit count or an exact place. Tranco, also in Pergamon, blends
several lists into one daily position per domain. This source counts page loads in one browser and
ranks each web address by itself, so www.example.com and app.example.com have their own bands.

Each file is kept as one sorted block of bytes, about 40 MB a month. Host names are stored back to
front, so a site and everything under it sit together.
"""

from __future__ import annotations

import asyncio
import gzip
import io
import re
import unicodedata
from array import array
from bisect import bisect_left
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import Memory, free_memory, read_file
from pergamon.providers.email_domains import _host

_HOSTS = ("raw.githubusercontent.com",)
_FILES = "https://raw.githubusercontent.com/zakird/crux-top-lists/main/data/global"
_PAGES = "https://github.com/zakird/crux-top-lists/blob/main/data/global"
_MAX_FILE_BYTES = 25_000_000
_MAX_ROWS = 3_000_000
# Half of what every file held when this was written. Fewer means a broken file.
_FEWEST_ROWS = 500_000
# Every file holds this many web addresses except 2022-05, which is short.
_FULL_ROWS = 1_000_000
_MONTHS_KEPT = 3
_FIRST_MONTH = "2021-02"
_SCHEME = re.compile(r"\W*[a-z][a-z0-9+.-]*:(?=//)", re.I)
_ROW = re.compile(rb"(https?)://([a-z0-9._-]+)(?::(\d+))?,(\d+)")
_SHARED_ENDING = re.compile(r"(?:ac|co|com|edu|gov|net|org)\.[a-z]{2}")
_MONTH_NAMES = "jan feb mar apr may jun jul aug sep oct nov dec".split()

Band = Literal[1000, 5000, 10000, 50000, 100000, 500000, 1000000]
Row = dict[str, Any]

_BASE_NOTE = (
    "A band is a group of places, not a visit count and not an exact place. Sites inside one band "
    "are in random order. Places count page loads worldwide in Chrome on computers and Android. "
    "Chrome on iPhone and other browsers are left out. Countries with little Chrome use, such as "
    "China, are under-counted. Each web address has its own band, so a company with several "
    "addresses can have more traffic than one band shows. Addresses under a site can belong to its "
    "customers, as on github.io."
)
_EMAIL_NOTE = (
    "An email address was read as its domain. A free mail domain such as gmail.com says nothing "
    "about the person's company."
)
_LINK_NOTE = (
    "A link was read as its site. A profile on a shared site such as linkedin.com gives that "
    "site's band, not the company's."
)
_CHANGE_NOTE = (
    "A move of one band can be small when a site sits near the edge of a band. Two months do not "
    "show what happened between them, and some sites have busy seasons. A company that changed its "
    "web address shows a fall at the old one, so check the new one too."
)


class _Sites(BaseModel, extra="forbid", str_strip_whitespace=True):
    domains: list[Annotated[str, Field(max_length=2_000)]] = Field(
        min_length=1,
        max_length=200,
        description=(
            "1 to 200 websites, such as example.com. A full link or an email address works too. "
            "www, http and https make no difference."
        ),
    )
    use_busiest_address: bool = Field(
        default=False,
        description=(
            "false sorts and filters by the site's own address, with or without www. true uses "
            "the most popular address under the site, such as app.example.com. Both are shown."
        ),
    )
    max_other_addresses: int = Field(
        default=5,
        ge=0,
        le=100,
        description="How many other addresses under each site to list, most popular first.",
    )

    @field_validator("domains", mode="before")
    @classmethod
    def _split(cls, value: object) -> object:
        """One pasted text of sites is a list too."""
        if isinstance(value, str):
            return [part for part in re.split(r"[,;\n]+", value) if part.strip()]
        return value


class RankSites(_Sites):
    top: Band | None = Field(
        default=None,
        description="Keep only sites in the top places, such as 100000 for the top 100,000.",
    )
    beyond: Band | None = Field(
        default=None,
        description=(
            "Keep only smaller sites, past this many places. Sites that are not listed count as "
            "smaller. Use it with top for a range."
        ),
    )

    @model_validator(mode="after")
    def _range(self) -> RankSites:
        if self.top and self.beyond and self.beyond >= self.top:
            raise ValueError("beyond must be a smaller number than top")
        return self


class CompareMonths(_Sites):
    from_month: str | None = Field(
        default=None,
        max_length=20,
        description=(
            "Earlier month, such as 2025-11 or November 2025. The first is 2021-02. Leave out for "
            "one year before to_month."
        ),
    )
    to_month: str | None = Field(
        default=None, max_length=20, description="Later month. Leave out for the latest one."
    )
    changed_only: bool = Field(
        default=False, description="true leaves out sites with no clear change of band."
    )

    @field_validator("from_month", "to_month")
    @classmethod
    def _known_month(cls, value: str | None) -> str | None:
        month = _month(value) if value else None
        if value and not month:
            raise ValueError("Write a month as 2025-11 or November 2025")
        if month and month < _FIRST_MONTH:
            raise ValueError(f"The first month on file is {_FIRST_MONTH}")
        return month


@dataclass(frozen=True, slots=True)
class _List:
    """One month. Each row holds a reversed host, scheme, port and band, split by tabs."""

    month: str
    bands: tuple[int, ...]
    rows: bytes
    ends: array[int]
    source_url: str
    fetched_at: datetime

    @property
    def gap(self) -> str:
        """What to say about a file that lacks part of its rows. Blank for a full one."""
        count = len(self.ends) - 1
        if count >= _FULL_ROWS:
            return ""
        return (
            f"The {self.month} list is incomplete, with {count:,} of {_FULL_ROWS:,} web addresses. "
            "A site missing from it may still have been popular."
        )

    def _row(self, place: int) -> bytes:
        return self.rows[self.ends[place] : self.ends[place + 1]]

    def starting(self, start: bytes) -> list[tuple[int, str]]:
        """Band and web address of every row that starts with these bytes."""
        count = range(len(self.ends) - 1)
        low = bisect_left(count, start, key=self._row)
        high = bisect_left(count, start + b"\xff", lo=low, key=self._row)
        found = []
        for place in range(low, high):
            host, scheme, port, band = self._row(place).decode().split("\t")
            name = ".".join(reversed(host.split(".")))
            found.append((int(band), f"{scheme}://{name}{port and ':' + port}"))
        return sorted(found)

    def has(self, start: bytes) -> bool:
        """Whether any row starts with these bytes."""
        count = range(len(self.ends) - 1)
        place = bisect_left(count, start, key=self._row)
        return place < len(count) and self._row(place).startswith(start)

    def places(self, band: int | None) -> tuple[int, float]:
        """The places a band covers. A site that is not listed comes after the last one."""
        if band is None:
            return self.bands[-1] + 1, float("inf")
        spot = self.bands.index(band)
        return (self.bands[spot - 1] if spot else 0) + 1, band

    def says(self, band: int | None) -> str | None:
        return f"{self.places(band)[0]:,} to {band:,}" if band else None


def _month(value: str) -> str | None:
    """2025-11 from 2025-11, 202511, 11/2025 or November 2025."""
    text = value.casefold()
    if found := re.fullmatch(r"(20\d\d)[-/ ]?(\d{1,2})", text):
        year, number = found[1], int(found[2])
    elif found := re.fullmatch(r"(\d{1,2})[-/ ](20\d\d)", text):
        year, number = found[2], int(found[1])
    elif found := re.fullmatch(r"([a-z]{3,9})\.?,? (20\d\d)", text):
        short = found[1][:3]
        year, number = found[2], _MONTH_NAMES.index(short) + 1 if short in _MONTH_NAMES else 0
    else:
        return None
    return f"{year}-{number:02}" if 1 <= number <= 12 else None


def _back(month: str, months: int) -> str:
    year, number = map(int, month.split("-"))
    year, before = divmod(year * 12 + number - 1 - months, 12)
    return f"{year}-{before + 1:02}"


def _reversed(host: str) -> bytes:
    return ".".join(reversed(host.split("."))).encode()


def _parse(content: bytes, month: str, source_url: str, fetched_at: datetime) -> _List:
    rows: list[bytes] = []
    bands: set[int] = set()
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(content)) as lines:
            if lines.readline(100).strip() != b"origin,rank":
                raise UpstreamError(f"The {month} list no longer has the columns origin and rank")
            for line in lines:
                found = _ROW.fullmatch(line.strip())
                if not found:
                    raise UpstreamError(f"The {month} list has a row that cannot be read")
                scheme, host, port, band = found.groups(b"")
                bands.add(int(band))
                name = b".".join(reversed(host.split(b".")))
                rows.append(b"\t".join((name, scheme, port, band)))
                if len(rows) > _MAX_ROWS:
                    raise UpstreamError(f"The {month} list is longer than {_MAX_ROWS:,} rows")
    except (OSError, EOFError) as exc:
        raise UpstreamError(f"The {month} list is cut off or not a gzip file. Try again.") from exc
    if len(rows) < _FEWEST_ROWS:
        raise UpstreamError(f"The {month} list has only {len(rows):,} rows. Try again later.")
    rows.sort()
    ends = array("I", [0])
    for row in rows:
        ends.append(ends[-1] + len(row))
    return _List(month, tuple(sorted(bands)), b"".join(rows), ends, source_url, fetched_at)


def _without_path(value: str) -> str:
    """A web or email address up to its path, query or fragment."""
    if named := re.search(r"<([^<>]+)>", value):
        value = named[1]
    start = _SCHEME.match(value)
    return re.split(r"[/?#\\]", value[start.end() + 2 :] if start else value, maxsplit=1)[0]


def _site(value: str) -> tuple[str | None, str]:
    """The site in a link, email or domain, without www. Or None and the reason."""
    host, reason = _host(_without_path(value).rpartition("@")[2])
    if not host:
        return None, reason
    if host.startswith("www.") and host.count(".") > 1:
        host = host[4:]
    if "." not in host:
        return None, "This is a name, not a web address. Pass the site, such as example.com."
    return host, ""


def _guesses(name: str, months: list[_List]) -> str:
    """Sites on the list that a company name may stand for, such as t-mobile.com."""
    plain = re.sub(r"[\u0300-\u036f'\u2019]", "", unicodedata.normalize("NFKD", name.casefold()))
    words = re.findall(r"[a-z0-9]+", plain)
    if not re.search(r"[a-z]", plain):
        return ""
    sites = dict.fromkeys(f"{mark.join(words)}.com" for mark in ("-", ""))
    listed = [site for site in sites if any(_own(month, site) for month in months)]
    if not listed:
        return ""
    return f" The list has {' and '.join(listed)}. Check that it is the right company first."


def _read(values: Iterable[str], months: list[_List]) -> tuple[dict[str, list[str]], list[Row]]:
    """Each site with the ways it was given, and what has no answer."""
    sites: dict[str, list[str]] = {}
    skipped: list[Row] = []
    for value in values:
        site, reason = _site(value)
        if not site:
            reason += _guesses(value, months)
        elif not any(_own(month, site) for month in months):
            ending = site.rpartition(".")[2]
            if _SHARED_ENDING.fullmatch(site):
                reason = "This is an ending that many sites share. Pass the full site."
            elif not any(month.has(f"{ending}.".encode()) for month in months):
                reason = f"No listed site ends in .{ending}. Check the spelling."
                reason += _guesses(site, months)
        if site and not reason:
            sites.setdefault(site, []).append(value)
        else:
            skipped.append({"given": value, "why": reason})
    return sites, skipped


def _own(month: _List, site: str) -> list[tuple[int, str]]:
    """The site's own addresses, with and without www, on the normal port."""
    found = [
        pair
        for name in (site, f"www.{site}")
        for scheme in ("https", "http")
        for pair in month.starting(_reversed(name) + f"\t{scheme}\t\t".encode())
    ]
    return sorted(found, key=lambda pair: pair[0])


def _addresses(pairs: Iterable[tuple[int, str]]) -> list[Row]:
    return [{"address": address, "band": band} for band, address in pairs]


def _look(month: _List, site: str, max_others: int) -> Row:
    """What one month says about a site."""
    name = _reversed(site)
    own = _own(month, site)
    everything = sorted(month.starting(name + b"\t") + month.starting(name + b"."))
    others = [pair for pair in everything if pair not in own]
    band, address = own[0] if own else (None, None)
    busiest, busiest_address = min([*own, *others], key=lambda pair: pair[0], default=(None, None))
    status = "listed" if own else "only_other_addresses" if others else "not_listed"
    return {
        "month": month.month,
        "status": status,
        "band": band,
        "places": month.says(band),
        "address": address,
        "own_addresses": _addresses(own),
        "busiest_band": busiest,
        "busiest_places": month.says(busiest),
        "busiest_address": busiest_address,
        "other_addresses": _addresses(others[:max_others]),
        "other_addresses_total": len(others),
    }


def _parent(month: _List, site: str) -> Row | None:
    """The nearest listed site above this one, such as example.com for shop.example.com."""
    labels = site.split(".")
    for start in range(1, len(labels) - 1):
        above = ".".join(labels[start:])
        if not _SHARED_ENDING.fullmatch(above) and (own := _own(month, above)):
            band = own[0][0]
            return {"site": above, "band": band, "places": month.says(band)}
    return None


def _why(month: _List, site: str, facts: Row, parent: Row | None) -> str:
    last = f"the top {month.bands[-1]:,}"
    if facts["band"]:
        text = f"{site} is in places {facts['places']} worldwide for {month.month}."
        if facts["busiest_band"] < facts["band"]:
            text += (
                f" {facts['busiest_address']} under it is more popular, in places "
                f"{facts['busiest_places']}."
            )
        return text
    if facts["busiest_band"]:
        return (
            f"{site} itself is not in {last} for {month.month}. {facts['busiest_address']} under "
            f"it is in places {facts['busiest_places']}. {month.gap}"
        ).rstrip()
    text = (
        f"{site} is not in {last} for {month.month}. Either fewer people use it, or Google "
        "leaves it out, as it does with sites closed to search engines. It can still have "
        "visitors."
    )
    if parent:
        text += (
            f" {parent['site']} above it is in places {parent['places']} and may belong to "
            "someone else."
        )
    return f"{text} {month.gap}".rstrip()


def _change(old: _List, old_band: int | None, new: _List, new_band: int | None) -> str:
    """Compare the places two bands cover. Files before October 2022 used wider bands."""
    if old_band is None or new_band is None:
        if old_band == new_band:
            return "not_listed"
        if (new if old_band else old).gap:
            return "unclear"
        return "entered" if new_band else "left"
    before, after = old.places(old_band), new.places(new_band)
    if before == after:
        return "same"
    if after[1] < before[0]:
        return "up"
    return "down" if after[0] > before[1] else "unclear"


def _change_why(
    site: str, change: str, old: Row, new: Row, measure: str, lists: list[_List]
) -> str:
    was, now = old["month"], new["month"]
    own = measure == "band"
    before, after = (row["places" if own else "busiest_places"] for row in (old, new))
    subject = site if own else f"The busiest address under {site}"
    absent = f"It is outside the top {lists[-1].bands[-1]:,}, or Google leaves it out."
    if before and after:
        unclear = (
            f"{subject} was in places {before} in {was} and {after} in {now}. The bands overlap,"
        )
    else:
        here, missing = (was, now) if before else (now, was)
        unclear = (
            f"{subject} was in places {before or after} in {here} and is missing from {missing},"
        )
    text = {
        "same": f"{subject} stayed in places {after} from {was} to {now}.",
        "up": f"{subject} rose from places {before} in {was} to {after} in {now}.",
        "down": f"{subject} fell from places {before} in {was} to {after} in {now}.",
        "entered": f"{subject} was not listed in {was} and is in places {after} in {now}.",
        "left": f"{subject} was in places {before} in {was} and is not listed in {now}. {absent}",
        "not_listed": f"{subject} is not listed in {was} or {now}. {absent}",
        "unclear": f"{unclear} so a change cannot be told.",
    }[change]
    under = [row for row in (old, new) if own and row["status"] == "only_other_addresses"]
    for row in under:
        text += (
            f" {row['busiest_address']} under it was in places {row['busiest_places']} in "
            f"{row['month']}."
        )
    if under:
        text += " Set use_busiest_address to true to compare the busiest address."
    gaps = [month.gap for month, row in zip(lists, (old, new), strict=True) if not row[measure]]
    return " ".join([text, *filter(None, gaps)])


class WebsitePopularityAdapter(SourceAdapter):
    provider_id = "crux-popularity"
    # Answers hold the sites and email addresses a caller passed.
    cacheable = False

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._latest = Memory()
        self._months = Memory()
        self._kept: set[str] = set()
        self._one_read = asyncio.Lock()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"sites.rank", "sites.compare_months"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Chrome website popularity",
            description=(
                "How popular a company's website is worldwide, as a band such as the top 10,000 "
                "of the top million. Counted from Chrome page loads each month since 2021. No "
                "visit counts."
            ),
            homepage="https://github.com/zakird/crux-top-lists",
            license=(
                "CC BY 4.0 for the Chrome UX Report data by Google. The zakird/crux-top-lists "
                "copy states no license of its own."
            ),
            attribution="Chrome UX Report by Google, copied by zakird/crux-top-lists",
            capabilities=(
                CapabilityDescriptor(
                    id="sites.rank",
                    summary=(
                        "How popular is this company's website? Compare competitors or keep only "
                        "domains with a large or small web audience. Gives a popularity band, "
                        "never a visit count."
                    ),
                    input_model=RankSites,
                ),
                CapabilityDescriptor(
                    id="sites.compare_months",
                    summary=(
                        "Is this company's website becoming more or less popular? Compares its "
                        "popularity band in two months, one year apart unless you choose."
                    ),
                    input_model=CompareMonths,
                ),
            ),
        )

    async def _load(self, month: str) -> _List:
        async def build() -> _List:
            url = f"{_FILES}/{month.replace('-', '')}.csv.gz"
            # One file at a time. Unpacking takes far more memory than the result.
            async with self._one_read:
                file = await read_file(
                    self._http,
                    self._settings,
                    provider=self.provider_id,
                    url=url,
                    allowed_hosts=_HOSTS,
                    max_bytes=_MAX_FILE_BYTES,
                )
                parsed = await asyncio.to_thread(
                    _parse, file.content, month, file.source_url, file.fetched_at
                )
                free_memory()
                return parsed

        if month not in self._kept and len(self._kept) >= _MONTHS_KEPT:
            self._months, self._kept = Memory(), set()
        self._kept.add(month)
        return await self._months.remember(month, build)

    async def _find_latest(self) -> str:
        """The newest month with a file. A month comes out in the middle of the next one."""
        month = _back(f"{datetime.now(UTC):%Y-%m}", 1)
        for _ in range(6):
            try:
                await self._load(month)
            except UpstreamError as exc:
                if exc.upstream_status != 404:
                    raise
                month = _back(month, 1)
            else:
                return month
        raise UpstreamError("The repository has no list for any of the last six months")

    async def _newest(self) -> _List:
        return await self._load(await self._latest.remember("month", self._find_latest))

    async def _chosen(self, month: str) -> _List:
        try:
            return await self._load(month)
        except UpstreamError as exc:
            if exc.upstream_status != 404:
                raise
            raise ResourceNotFound(
                f"There is no list for {month}. A month comes out in the middle of the next one."
            ) from exc

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        self.capability(capability_id)
        if capability_id == "sites.rank":
            return await self._rank(cast(RankSites, options))
        return await self._compare(cast(CompareMonths, options))

    async def _rank(self, options: RankSites) -> AdapterResult:
        month = await self._newest()
        sites, skipped = _read(options.domains, [month])
        measure = "busiest_band" if options.use_busiest_address else "band"
        rows: list[Row] = []
        for site, given in sites.items():
            facts = _look(month, site, options.max_other_addresses)
            parent = None if facts["busiest_band"] else _parent(month, site)
            rows.append(
                {
                    "site": site,
                    "given": given,
                    **facts,
                    "parent_site": parent,
                    "why": _why(month, site, facts, parent),
                }
            )
        rows.sort(key=lambda row: month.places(row[measure]))
        kept, left_out = [], []
        for row in rows:
            low, high = month.places(row[measure])
            fits = high <= (options.top or float("inf")) and low > (options.beyond or 0)
            if fits:
                kept.append(row)
            else:
                left_out.append({key: row[key] for key in ("site", "given", measure, "why")})
        return self._result(
            options, [month], kept, left_out, skipped, Counter(row["status"] for row in rows)
        )

    async def _compare(self, options: CompareMonths) -> AdapterResult:
        new = await (self._chosen(options.to_month) if options.to_month else self._newest())
        start = options.from_month or max(_back(new.month, 12), _FIRST_MONTH)
        if start >= new.month:
            raise InvalidOptions(f"from_month must be before {new.month}")
        old = await self._chosen(start)
        sites, skipped = _read(options.domains, [old, new])
        measure = "busiest_band" if options.use_busiest_address else "band"
        rows: list[Row] = []
        for site, given in sites.items():
            before, after = (_look(m, site, options.max_other_addresses) for m in (old, new))
            change = _change(old, before[measure], new, after[measure])
            rows.append(
                {
                    "site": site,
                    "given": given,
                    "change": change,
                    "from": before,
                    "to": after,
                    "why": _change_why(site, change, before, after, measure, [old, new]),
                }
            )
        order = ("up", "entered", "down", "left", "unclear", "same", "not_listed")
        rows.sort(key=lambda row: order.index(row["change"]))
        clear = order[:4] if options.changed_only else order
        kept = [row for row in rows if row["change"] in clear]
        left_out = [
            {key: row[key] for key in ("site", "given", "change", "why")}
            for row in rows
            if row["change"] not in clear
        ]
        counts = Counter(row["change"] for row in rows)
        return self._result(options, [old, new], kept, left_out, skipped, counts)

    def _result(
        self,
        options: _Sites,
        months: list[_List],
        rows: list[Row],
        left_out: list[Row],
        skipped: list[Row],
        counts: Counter[str],
    ) -> AdapterResult:
        notes = [_BASE_NOTE]
        if len(months) > 1:
            notes.append(_CHANGE_NOTE)
        if skipped:
            notes.insert(0, f"Values without an answer: {len(skipped)}. See skipped for why.")
        if left_out:
            notes.insert(0, f"Sites that do not fit the filter: {len(left_out)}. See left_out.")
        notes[:0] = [month.gap for month in months if month.gap]
        if any("@" in _without_path(value) for value in options.domains):
            notes.append(_EMAIL_NOTE)
        if any(re.search(r"\w/[^\s/?#]", value) for value in options.domains):
            notes.append(_LINK_NOTE)
        return AdapterResult(
            data={
                "sites": cast(JsonValue, rows),
                "count": len(rows),
                "counts": dict(counts),
                "left_out": cast(JsonValue, left_out),
                "skipped": cast(JsonValue, skipped),
                "month": months[-1].month,
                "compared_with": months[0].month if len(months) > 1 else None,
                "bands": list(months[-1].bands),
                "files": [
                    {
                        "month": month.month,
                        "url": _page(month),
                        "web_addresses": len(month.ends) - 1,
                        "read_at": month.fetched_at.isoformat(),
                    }
                    for month in months
                ],
                "note": " ".join(notes),
            },
            source_urls=[month.source_url for month in months],
            page=Page(total=len(rows)),
            primitives=[self._primitive(row, months[-1]) for row in rows],
        )

    def _primitive(self, row: Row, month: _List) -> Primitive:
        moved = "change" in row
        return Observation(
            id=f"{self.provider_id}:{row['site']}:{month.month}",
            provider=self.provider_id,
            title=f"{row['site']} popularity in {month.month}",
            summary=row["why"],
            url=_page(month),
            identifiers={"domain": row["site"]},
            labels=[row["change"] if moved else row["status"]],
            metric="popularity_band_change" if moved else "popularity_band",
            value=row["change"] if moved else row["band"],
            unit=None if moved else "last place in the band",
            observed_at=datetime.combine(
                date.fromisoformat(f"{month.month}-01"), datetime.min.time(), UTC
            ),
            dimensions={"month": month.month},
            attributes={key: v for key, v in row.items() if key not in ("given", "why", "site")},
        )


def _page(month: _List) -> str:
    return f"{_PAGES}/{month.month.replace('-', '')}.csv.gz"


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [WebsitePopularityAdapter(settings, http)]
