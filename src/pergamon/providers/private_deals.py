"""Funding rounds and acquisitions of private companies, from sources that need no SEC filing.

PR Newswire carries the announcements that companies pay to publish. Its search and its category
pages cover about a year. The Federal Trade Commission lists large mergers whose
waiting period it ended early, with the names of both sides.

An announcement is the company's own word. The amount, round and lead investor come from its
headline and first lines, and a row keeps the headline so that they can be checked.
"""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any, Literal, cast
from urllib.parse import urlencode, urljoin

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Event, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.deal_headlines import Left, read_purchase, speaks_of_a_purchase

_WIRE = "https://www.prnewswire.com"
_WIRE_HOST = "www.prnewswire.com"
_LISTS = {
    "funding": ("venture-capital-list", "financing-agreements-list"),
    "acquisition": ("acquisitions-mergers-and-takeovers-list",),
}
_TOPIC = {"funding": "funding", "acquisition": "acquisition"}
_PAGE_SIZE = 100
_PAGES = 10  # About sixty days of the list of acquisitions.

_FTC = "https://api.ftc.gov/v0/hsr-early-termination-notices"
_FTC_HOST = "api.ftc.gov"
_FTC_PAGE = "https://www.ftc.gov/enforcement/premerger-notification-program"
# The public key that the government's API service prints in its own manual.
_FTC_KEY = "DEMO_KEY"

Deal = Literal["funding", "acquisition"]

_MONEY = re.compile(
    r"(?P<sign>US\$|C\$|A\$|HK\$|S\$|R\$|USD|CAD|EUR|GBP|RMB|INR|KRW|JPY|CHF|SEK|NOK|DKK|SGD|[$€£¥₹])\s?"
    r"(?P<number>\d[\d,]*(?:\.\d+)?)\s?(?P<scale>thousand|million|billion|mn|bn|[kmb]\b)?"
    r"(?P<after>\s(?:USD|CAD|AUD|SGD|HKD|NZD|MXN)\b)?"
    r"(?!\S*\s*(?:post-money |pre-money )?valuation)",
    re.IGNORECASE,
)
_SCALE = {"k": 10**3, "t": 10**3, "m": 10**6, "b": 10**9}
_ROUND = re.compile(
    r"\b(?:pre-?seed|seed|(?:pre-)?series (?:pre-)?[a-k]\d?\+?|"
    r"growth (?:equity|capital|round|investment)|"
    r"bridge round|venture round)\b",
    re.IGNORECASE,
)
_RAISING = re.compile(
    r"\b(?:raises?|raised|secures?|secured|closes?|closed|completes?|completed|lands?|landed|"
    r"announces?|announced|receives?|received|expands?|emerges?|launch(?:es|ed)?|bags|nabs)\b",
    re.IGNORECASE,
)
_CAPITAL = re.compile(r"\b(?:funding|financing|investment|capital|round)\b", re.IGNORECASE)
# Loans, share sales of listed companies, new funds and the notices of lawyers are no round.
_NO_ROUND = re.compile(
    r"\b(?:loans?|credit|debt|notes|bonds?|offering|warrants?|facility|refinanc\w*|warehouse|"
    r"clo|tax equity|mortgage|grants?|fund(?: [ivx]+| \d+)?(?= |$)|funds|"
    r"raises? (?:alarm|awareness|guidance|dividend)|represents?|market (?:worth|to reach|size))\b",
    re.IGNORECASE,
)
# These rule a round out even when the headline names a series.
_SHARES = re.compile(
    r"\b(?:preferred stock|offering|warrants?|federal|market (?:worth|to reach|size))\b",
    re.IGNORECASE,
)
# An amount that tells the size of a company, and not what was paid for it.
_SIZE_BEFORE = re.compile(
    r"\b(?:with|over|surpass\w*|overseeing|manag\w+|adding)[^,$]{0,20}$", re.I
)
_SIZE_AFTER = re.compile(
    r"^\+? ?(?:in |of )?(?:(?:client|annual|total|combined|private|regulatory) )*"
    r"(?:au[ma]\b|assets|revenues?|sales|ria\b|per |a share|valuation|placement)",
    re.IGNORECASE,
)
_LEFT_OUT: dict[Left, str] = {
    "news_about_a_deal": "news about a deal, such as a closing date, a vote or a dividend",
    "adviser_or_law_firm": "notices of advisers and law firms",
    "property_or_rights": "land, buildings and rights",
    "no_buyer_or_company_named": "headlines that do not name both sides",
}
_NAME = r"(?:[A-Z0-9][\w&'\u2019-]*(?:\.\w+)*|and|of|&)"
_LEADS = re.compile(rf"\b(?i:(?:co-)?led by) (?!CEO|Dr\b|President)(?P<who>{_NAME}(?: {_NAME})*)")
_LISTED = re.compile(
    r"\((?:NYSE|NASDAQ|TSXV?|TSX-V|CSE|LSE|AIM|ASX|OTC\w*|HKEX|SGX|Euronext)\b[^)]*:", re.IGNORECASE
)


class Announcements(BaseModel, extra="forbid", str_strip_whitespace=True):
    deal: Deal = Field(
        default="funding",
        description="funding for rounds raised, acquisition for companies bought.",
    )
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Keep announcements whose headline names this company.",
    )
    words: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "Words the text must hold, such as an industry or a city. For example robotics. Put a "
            'phrase in quotation marks, such as "series B".'
        ),
    )
    since: date | None = Field(
        default=None, description="First day of the announcement. A year ago when left out."
    )
    until: date | None = Field(
        default=None,
        description=(
            "Last day of the announcement. To read further back, set it to the read_back_to of "
            "the answer before."
        ),
    )
    limit: int = Field(default=25, ge=1, le=200)

    @model_validator(mode="after")
    def _order(self) -> Announcements:
        if self.since and self.until and self.since > self.until:
            raise ValueError("since is after until")
        return self


class Clearances(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="Part of the name of the buyer, the seller or the company bought.",
    )
    since: date | None = Field(
        default=None, description="First day of the FTC's decision. A year ago when left out."
    )
    until: date | None = None
    limit: int = Field(default=25, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)

    @model_validator(mode="after")
    def _order(self) -> Clearances:
        if self.since and self.until and self.since > self.until:
            raise ValueError("since is after until")
        return self


def _clean(text: str) -> str:
    return " ".join(text.split())


def _day(text: str) -> date | None:
    match = re.match(r"([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4})", text)
    if match:
        return datetime.strptime(" ".join(match.groups()), "%b %d %Y").date()
    # The announcements of the running day carry only their hour.
    return datetime.now(UTC).date() if re.match(r"\d{1,2}:\d\d\b", text) else None


class _Release(BaseModel):
    day: date
    title: str
    lead: str
    url: str


@dataclass(slots=True)
class _Reading:
    """What was read so far, and what was passed over."""

    kept: dict[str, _Release] = field(default_factory=dict)
    left: Counter[Left] = field(default_factory=Counter)
    seen: set[str] = field(default_factory=set)
    pages: dict[str, tuple[list[_Release], int, int]] = field(default_factory=dict)
    reached: list[date] = field(default_factory=list)  # Lists that go on beyond this day.


def read_releases(page: str, address: str) -> tuple[list[_Release], int]:
    """The announcements of one page and how many cards it holds."""
    soup = BeautifulSoup(page, "html.parser")
    cards = soup.select("div.newsCards")
    if not cards:
        if "No Results Found" in page:
            return [], 0
        raise UpstreamError("PR Newswire sent a page without announcements in the known form")
    found = []
    for card in cards:
        heading = card.find("h3")
        small = heading.find("small") if heading else None
        link = card.find("a", href=re.compile(r"^/news-releases/.+\.html"))
        if heading is None or small is None or link is None:
            continue
        given = _day(_clean(small.get_text(" ")))
        small.extract()
        lead = card.find("p")
        if given:
            found.append(
                _Release(
                    day=given,
                    title=_clean(heading.get_text(" ")),
                    lead=_clean(lead.get_text(" ")) if lead else "",
                    url=urljoin(address, str(link["href"])),
                )
            )
    if not found:
        raise UpstreamError("PR Newswire sent announcements without a date or headline")
    return found, len(cards)


def is_round(title: str) -> bool:
    if _SHARES.search(title) or not _RAISING.search(title):
        return False
    if _NO_ROUND.search(title) and not _ROUND.search(title):
        return False
    return bool(_ROUND.search(title) or (_MONEY.search(title) and _pays_in(title)))


def _pays_in(title: str) -> bool:
    return bool(re.search(r"\brais(?:es?|ed)\b", title, re.IGNORECASE) or _CAPITAL.search(title))


def _amount(text: str) -> tuple[str | None, int | None]:
    match = _MONEY.search(text)
    if match is None or not match["scale"] and len(match["number"]) < 6:
        return None, None
    scale = _SCALE[match["scale"][0].lower()] if match["scale"] else 1
    dollars = match["sign"].upper() in ("$", "US$", "USD")
    other = match["after"] and match["after"].strip().upper() != "USD"
    value = round(float(match["number"].replace(",", "")) * scale)
    return _clean(match[0]), value if dollars and not other else None


def funding_facts(title: str, lead: str) -> dict[str, JsonValue]:
    verb = _RAISING.search(title)
    name = title[: verb.start()] if verb else ""
    money, dollars = _amount(title)
    stage = _ROUND.search(title) or _ROUND.search(lead)
    leader = _LEADS.search(title) or _LEADS.search(lead)
    facts: dict[str, JsonValue] = {
        "company": _clean(re.sub(r",.*| (?:has|successfully|today)\s*$", "", name)) or None,
        "amount": money,
        "amount_usd": dollars,
        "round": stage[0] if stage else None,
        "led_by": re.sub(r"(?: and| of)+$", "", leader["who"]) if leader else None,
    }
    # The first lines can speak of an earlier round, so say when a fact stands only there.
    if below := [
        name
        for name, match in (("round", stage), ("led_by", leader))
        if match and match.string != title
    ]:
        facts["not_in_headline"] = cast(JsonValue, below)
    return facts


def acquisition_facts(title: str, lead: str) -> dict[str, JsonValue] | Left:
    """Both sides of a purchase, or why the headline tells of none."""
    deal = read_purchase(title, lead)
    if isinstance(deal, str):
        return deal
    money, dollars = _amount(title)
    if found := _MONEY.search(title):
        before, after = title[: found.start()], title[found.end() :]
        if _SIZE_BEFORE.search(before) or _SIZE_AFTER.match(after):
            money, dollars = None, None
    facts: dict[str, JsonValue] = {
        "buyer": deal.buyer,
        "bought": deal.bought,
        "stage": deal.stage,
        "amount": money,
        "amount_usd": dollars,
    }
    if deal.merging:
        facts["merging"] = list(deal.merging)
    if deal.share:
        facts["share_bought"] = deal.share
    if deal.seller:
        facts["seller"] = deal.seller
    if deal.from_first_lines:
        facts["not_in_headline"] = ["buyer", "bought"]
    return facts


def _names(company: str, text: str) -> bool:
    words = re.findall(r"\w+", company.casefold())
    return bool(re.search(r"\b" + r"\W+".join(map(re.escape, words)) + r"\b", text.casefold()))


class PrivateDeals(SourceAdapter):
    provider_id = "private-deals"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Funding and acquisition announcements",
            description=(
                "Venture funding and acquisitions that companies announced on PR Newswire, and "
                "large mergers that the Federal Trade Commission cleared early. Covers private "
                "companies that file nothing with the SEC."
            ),
            homepage=_WIRE,
            license="Announcements belong to the companies that wrote them. FTC data is public.",
            attribution="PR Newswire and the US Federal Trade Commission",
            capabilities=(
                CapabilityDescriptor(
                    id="announcements.search",
                    summary=(
                        "Which private companies raised venture funding or were acquired? With the "
                        "announced amount, series and lead investor, or the buyer and the company "
                        "bought, by company, industry words and date."
                    ),
                    input_model=Announcements,
                ),
                CapabilityDescriptor(
                    id="clearances.search",
                    summary=(
                        "Which large acquisitions did the FTC clear early, with buyer, seller and "
                        "company bought? Includes private equity buyers and private companies."
                    ),
                    input_model=Clearances,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"announcements.search", "clearances.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "clearances.search":
            return await self._clearances(cast(Clearances, options))
        return await self._announcements(cast(Announcements, options))

    # ------------------------------------------------------------- announcements

    def _addresses(self, options: Announcements, until: date) -> list[str]:
        if not options.company and not options.words:
            # The lists start at the first hour of the day that is asked for and go back in time.
            start = until + timedelta(days=1)
            day = {"month": f"{start:%m}", "day": f"{start:%d}", "year": f"{start:%Y}"}
            query = f"{urlencode(day)}&" if start <= datetime.now(UTC).date() else ""
            return [
                f"{_WIRE}/news-releases/financial-services-latest-news/{name}/?{query}"
                for name in _LISTS[options.deal]
            ]
        asked = [f'"{options.company}"'] if options.company else []
        if options.words:
            asked.append(options.words)
        # The headline of a named company is checked here, so its search needs no other word.
        if not options.company:
            asked.append(_TOPIC[options.deal])
        return [f"{_WIRE}/search/news/?{urlencode({'keyword': ' '.join(asked)})}&"]

    async def _page(
        self, address: str, number: int, reading: _Reading
    ) -> tuple[list[_Release], int, int]:
        """The announcements of a page, its cards and the results that the whole search has."""
        url = f"{address}page={number}&pagesize={_PAGE_SIZE}"
        if url in reading.pages:  # The search for the first day has read it.
            return reading.pages[url]
        reply = await self._http.get(url, allowed_hosts=(_WIRE_HOST,), timeout_seconds=45)
        ensure_success(reply, provider="PR Newswire")
        releases, cards = read_releases(reply.text, url)
        total = re.search(r'data-totallist="(\d+)"', reply.text)
        reading.pages[url] = releases, cards, int(total[1]) if total else 0
        return reading.pages[url]

    async def _first_page(self, address: str, until: date, reading: _Reading) -> int:
        """The page of a search on which a day begins. A search takes no date itself."""
        releases, _, total = await self._page(address, 1, reading)
        low, high = 1, -(-total // _PAGE_SIZE)
        if not releases or min(each.day for each in releases) <= until:
            return 1
        while low < high:
            middle = (low + high) // 2
            releases, _, _ = await self._page(address, middle, reading)
            if not releases or min(each.day for each in releases) <= until:
                high = middle
            else:
                low = middle + 1
        return low

    async def _read(
        self, address: str, since: date, until: date, options: Announcements, reading: _Reading
    ) -> None:
        first, kept = 1, 0
        if "/search/" in address and until < datetime.now(UTC).date():
            first = await self._first_page(address, until, reading)
        for number in range(first, first + _PAGES):
            releases, cards, _ = await self._page(address, number, reading)
            for release in releases:
                key = release.title.casefold()
                if not since <= release.day <= until or key in reading.seen:
                    continue
                if options.company and not _names(options.company, release.title):
                    continue
                reading.seen.add(key)
                if options.deal == "funding":
                    fits = is_round(release.title)
                elif fits := speaks_of_a_purchase(release.title):
                    facts = acquisition_facts(release.title, release.lead)
                    if isinstance(facts, str):
                        reading.left[facts] += 1
                        fits = False
                if fits:
                    reading.kept[key] = release
                    kept += 1
            last = min((release.day for release in releases), default=since)
            if cards < _PAGE_SIZE or last < since:
                return
            if kept >= options.limit:
                break
        reading.reached.append(last)

    async def _announcements(self, options: Announcements) -> AdapterResult:
        until = options.until or datetime.now(UTC).date()
        since = options.since or until - timedelta(days=365)
        reading = _Reading()
        for address in self._addresses(options, until):
            await self._read(address, since, until, options, reading)
        complete = not reading.reached
        found = sorted(reading.kept.values(), key=lambda each: each.day, reverse=True)
        shown = found[: options.limit]
        rows = [self._row(release, options.deal) for release in shown]
        notes = [
            "These are the companies' own announcements on one news wire. A round or sale that was "
            "announced elsewhere, or never, is not here.",
            "company, buyer, bought, amount, round and led_by are read from the headline and first "
            "lines. Open the link before you rely on one.",
        ]
        if options.deal == "acquisition":
            notes.append(
                "stage is the headline's word: agreed, completed, or announced when it says "
                "neither. merging names two sides that join, and neither is said to buy the other."
            )
        if reading.left:
            told = ", ".join(f"{n} {_LEFT_OUT[kind]}" for kind, n in reading.left.most_common())
            notes.append(f"Left out as no purchase of a company: {told}.")
        back = max(reading.reached) if reading.reached else None
        if len(found) > len(shown):  # A later question must not pass over what was not shown.
            back = max(back or shown[-1].day, shown[-1].day)
        if back:
            notes.append(
                f"The answer goes back to {back.isoformat()}. Older ones can exist. Set until to "
                "that day to read on, or raise limit."
            )
        if options.company and not rows:
            notes.append(
                "No headline of this kind names the company. sec-form-d offerings.search shows the "
                "rounds that US companies must file."
            )
        data: dict[str, JsonValue] = {
            "deals": cast(JsonValue, rows),
            "count": len(rows),
            "found": len(found),
            "announcements_read": sum(page[1] for page in reading.pages.values()),
            "since": since.isoformat(),
            "until": until.isoformat(),
            "read_back_to": back.isoformat() if back else None,
            "notes": cast(JsonValue, notes),
        }
        if options.deal == "acquisition":
            data["left_out"] = cast(JsonValue, dict(reading.left))
        return AdapterResult(
            data=data,
            source_urls=list(reading.pages),
            page=Page(total=len(found) if complete else None),
            primitives=[
                self._event(release.title, release.day, release.url, row)
                for release, row in zip(shown, rows, strict=True)
            ],
        )

    @staticmethod
    def _row(release: _Release, deal: Deal) -> dict[str, JsonValue]:
        read = funding_facts if deal == "funding" else acquisition_facts
        facts = cast("dict[str, JsonValue]", read(release.title, release.lead))
        row: dict[str, JsonValue] = {
            **facts,
            "announced": release.day.isoformat(),
            "headline": release.title,
            "first_lines": release.lead,
            "link": release.url,
        }
        if _LISTED.search(f"{release.title} {release.lead}"):
            row["names_a_listed_company"] = True
        return row

    # ---------------------------------------------------------------- clearances

    async def _clearances(self, options: Clearances) -> AdapterResult:
        until = options.until or datetime.now(UTC).date()
        since = options.since or until - timedelta(days=365)
        asked: list[tuple[str, str]] = []

        def where(name: str, path: str, operator: str, value: str, group: str = "") -> None:
            key = f"filter[{name}][condition]"
            asked.extend(
                [(f"{key}[path]", path), (f"{key}[operator]", operator), (f"{key}[value]", value)]
            )
            if group:
                asked.append((f"{key}[memberOf]", group))

        where("since", "date", ">=", since.isoformat())
        where("until", "date", "<=", until.isoformat())
        if options.company:
            asked.append(("filter[either][group][conjunction]", "OR"))
            where("parties", "title", "CONTAINS", options.company, "either")
            where("entities", "acquired-entities", "CONTAINS", options.company, "either")
        asked += [
            ("page[limit]", str(options.limit)),
            ("page[offset]", str(options.offset)),
            ("sort", "-date"),
        ]
        url = f"{_FTC}?{urlencode(asked)}"
        reply = await self._http.get(
            f"{url}&{urlencode({'api_key': _FTC_KEY})}",
            allowed_hosts=(_FTC_HOST,),
            timeout_seconds=45,
        )
        ensure_success(reply, provider="The FTC")
        body: Any = reply.json()
        notices = body.get("data") if isinstance(body, dict) else None
        total = (body.get("meta") or {}).get("count") if isinstance(body, dict) else None
        if not isinstance(notices, list) or not isinstance(total, int):
            raise UpstreamError("The FTC sent no list of notices in the known form")
        rows: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for notice in notices:
            facts: Any = notice.get("attributes") if isinstance(notice, dict) else None
            try:
                day = date.fromisoformat(str(facts["date"]))
                row: dict[str, JsonValue] = {
                    "buyer": facts["acquiring-party"],
                    "seller": facts["acquired-party"],
                    "bought": facts["acquired-entities"],
                    "cleared": day.isoformat(),
                    "transaction_number": facts["transaction-number"],
                }
            except (TypeError, KeyError, ValueError) as exc:
                raise UpstreamError("The FTC sent a notice in an unknown form") from exc
            rows.append(row)
            primitives.append(self._event(f"{row['buyer']} acquires {row['seller']}", day, "", row))
        after = options.offset + len(rows)
        return AdapterResult(
            data={
                "clearances": cast(JsonValue, rows),
                "count": len(rows),
                "total": total,
                "since": since.isoformat(),
                "until": until.isoformat(),
                "notes": [
                    "The FTC lists only deals above the size that must be notified, about $130 "
                    "million, and only when the parties asked for an early end of the waiting "
                    "period and got it. Most smaller deals are never listed.",
                    "A clearance allows a deal. It does not prove that the deal closed. The seller "
                    "is the parent of the company bought, or the company itself.",
                ],
            },
            source_urls=[url],
            page=Page(total=total, next_cursor=str(after) if after < total and rows else None),
            primitives=primitives,
        )

    def _event(self, title: str, day: date, link: str, row: dict[str, JsonValue]) -> Event:
        key = re.sub(r"\W+", "-", f"{day.isoformat()} {title.casefold()}").strip("-")[:160]
        return Event(
            id=f"{self.provider_id}:{key}",
            provider=self.provider_id,
            title=title,
            name=title,
            start_at=datetime.combine(day, time(), UTC),
            url=link or _FTC_PAGE,
            attributes=row,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [PrivateDeals(http)]
