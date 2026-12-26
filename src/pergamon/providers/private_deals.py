"""Funding rounds and acquisitions of private companies, from sources that need no SEC filing.

PR Newswire carries the announcements that companies pay to publish. Its search covers about a year
and its category pages the last weeks. The Federal Trade Commission lists large mergers whose
waiting period it ended early, with the names of both sides.

An announcement is the company's own word. The amount, round and lead investor come from its
headline and first lines, and a row keeps the headline so that they can be checked.
"""

from __future__ import annotations

import re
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

_WIRE = "https://www.prnewswire.com"
_WIRE_HOST = "www.prnewswire.com"
_LISTS = {
    "funding": ("venture-capital-list", "financing-agreements-list"),
    "acquisition": ("acquisitions-mergers-and-takeovers-list",),
}
_TOPIC = {"funding": "funding", "acquisition": "acquisition"}
_PAGE_SIZE = 100
_PAGES = 3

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
_BUYING = re.compile(
    r"\b(?:acquires?|acquired|acquiring|acquisitions?|merges?|merger|buys|to purchase)\b",
    re.IGNORECASE,
)
_NO_DEAL = re.compile(
    r"\b(?:alert|investigat\w+|shareholders? (?:rights|are)|class action|customer acquisition|"
    r"talent acquisition|market (?:worth|to reach|size)|represents?|own shares|outstanding shares|"
    # Buildings and land change hands on the same pages.
    r"acres?|sf|square feet|sq\.? ?ft|units?|apartments?|multifamily|shopping center|"
    r"industrial (?:property|center|park)|theater site|land)\b",
    re.IGNORECASE,
)
_TO_BUY = r"(?:acquires?|acquired|buys|purchases|merges with)"
_BUYER_TARGET = re.compile(
    rf"^(?P<buyer>.+?) (?:has |successfully |completes? |to |will |signs? .{{0,40}}?to |"
    rf"agrees to |enters .{{0,60}}?to |announces .{{0,40}}?to )*"
    rf"(?:{_TO_BUY}|(?:completes?|completed|closes?|closed|announces?|announced|finalizes?) "
    r"(?:[\w-]+ ){0,4}?acquisition of|"
    r"(?:expands?|strengthens?|enhances?|grows?|broadens?|deepens?)\b.{0,80}? "
    r"(?:with|through|via|by) (?:[\w-]+ ){0,3}?acquisition of) (?P<target>.+?)"
    r"(?:,|;| [-\u2013\u2014] | to | from | for | in | expanding | strengthening | and expands |$)",
    re.IGNORECASE,
)
_BOUGHT = re.compile(
    r"^(?P<target>.+?) (?:to be |has been |is |was )?acquired by (?P<buyer>.+?)"
    r"(?:,|;| [-\u2013\u2014] | to | for | in |$)",
    re.IGNORECASE,
)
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
    until: date | None = None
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


def is_deal(title: str, deal: Deal) -> bool:
    if deal == "acquisition":
        return bool(_BUYING.search(title)) and not _NO_DEAL.search(title)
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


def acquisition_facts(title: str) -> dict[str, JsonValue]:
    match = _BOUGHT.match(title) or _BUYER_TARGET.match(title)
    money, dollars = _amount(title)
    return {
        "buyer": _party(match["buyer"]) if match else None,
        "bought": _party(match["target"]) if match else None,
        "amount": money,
        "amount_usd": dollars,
    }


def _party(text: str) -> str:
    """A name without its stock symbol and without what a headline sets before a colon."""
    return _clean(re.sub(r"^.*: ", "", re.sub(r"\([^)]*:[^)]*\)", "", text)))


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

    def _addresses(self, options: Announcements) -> list[str]:
        if not options.company and not options.words:
            return [
                f"{_WIRE}/news-releases/financial-services-latest-news/{name}/?"
                for name in _LISTS[options.deal]
            ]
        asked = [f'"{options.company}"'] if options.company else []
        if options.words:
            asked.append(options.words)
        # The headline of a named company is checked here, so its search needs no other word.
        if not options.company:
            asked.append(_TOPIC[options.deal])
        return [f"{_WIRE}/search/news/?{urlencode({'keyword': ' '.join(asked)})}&"]

    async def _announcements(self, options: Announcements) -> AdapterResult:
        until = options.until or datetime.now(UTC).date()
        since = options.since or until - timedelta(days=365)
        kept: dict[str, _Release] = {}
        urls: list[str] = []
        read = 0
        reached: list[date] = []
        complete = True
        for address in self._addresses(options):
            for number in range(1, _PAGES + 1):
                url = f"{address}page={number}&pagesize={_PAGE_SIZE}"
                reply = await self._http.get(url, allowed_hosts=(_WIRE_HOST,), timeout_seconds=45)
                ensure_success(reply, provider="PR Newswire")
                releases, cards = read_releases(reply.text, url)
                urls.append(url)
                read += cards
                for release in releases:
                    fits = since <= release.day <= until and is_deal(release.title, options.deal)
                    if fits and (not options.company or _names(options.company, release.title)):
                        kept.setdefault(release.title.casefold(), release)
                last = min((release.day for release in releases), default=since)
                if cards < _PAGE_SIZE or last < since:
                    break
            else:
                complete = False
                reached.append(last)
        found = sorted(kept.values(), key=lambda each: each.day, reverse=True)
        shown = found[: options.limit]
        rows = [self._row(release, options.deal) for release in shown]
        notes = [
            "These are the companies' own announcements on one news wire. A round or sale that was "
            "announced elsewhere, or never, is not here.",
            "company, buyer, amount, round and led_by are read from the headline and first lines. "
            "Open the link before you rely on one.",
        ]
        if not complete:
            notes.append(
                f"Only the newest {_PAGE_SIZE * _PAGES} results were read, back to "
                f"{max(reached).isoformat()}. Give words or a company to reach older ones."
            )
        if options.company and not rows:
            notes.append(
                "No headline of this kind names the company. sec-form-d offerings.search shows the "
                "rounds that US companies must file."
            )
        return AdapterResult(
            data={
                "deals": cast(JsonValue, rows),
                "count": len(rows),
                "found": len(found),
                "announcements_read": read,
                "since": since.isoformat(),
                "until": until.isoformat(),
                "notes": cast(JsonValue, notes),
            },
            source_urls=urls,
            page=Page(total=len(found) if complete else None),
            primitives=[
                self._event(release.title, release.day, release.url, row)
                for release, row in zip(shown, rows, strict=True)
            ],
        )

    @staticmethod
    def _row(release: _Release, deal: Deal) -> dict[str, JsonValue]:
        facts = (
            funding_facts(release.title, release.lead)
            if deal == "funding"
            else acquisition_facts(release.title)
        )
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
