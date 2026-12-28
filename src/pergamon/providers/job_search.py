"""Which companies advertise a role, or name a product in their ads.

One company's board answers for that company. These public job sites search the ads of many
employers at once. Dice has technology jobs in the United States, Talent.com has every trade in the
United States and Himalayas has remote jobs with the whole text of each ad.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, cast
from urllib.parse import urljoin

from bs4 import BeautifulSoup, Tag
from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.banks import US_STATES
from pergamon.contracts import AdapterResult, Page
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_errors
from pergamon.primitive_utils import parse_datetime
from pergamon.primitives import JobPosting
from pergamon.providers.utils import as_list, as_object

Site = Literal["dice", "talent", "himalayas"]
_NAMES: dict[str, str] = {"dice": "Dice", "talent": "Talent.com", "himalayas": "Himalayas"}
_COVERS = {
    "dice": "technology jobs in the United States",
    "talent": "jobs of every trade in the United States",
    "himalayas": "remote jobs in many countries",
}
_FLIGHT = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)</script>', re.S)
_AGENCY = re.compile(
    r"\b(?:staffing|recruit\w*|talent|resourcing|consultants? group|headhunt\w*|personnel"
    r"|employment (?:group|agency|services|solutions)|locum\w*)\b",
    re.I,
)


class EmployersHiring(BaseModel, extra="forbid", str_strip_whitespace=True):
    role: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description="The job, such as security engineer or diesel technician.",
    )
    product: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description=(
            "A product, tool or skill that the ad must name, such as Splunk. Ads whose text does "
            "not show the name are left out and counted."
        ),
    )
    location: str | None = Field(
        default=None,
        min_length=2,
        max_length=80,
        description=(
            "A US city or state, such as Dallas, TX. Remote-only jobs of Himalayas are then left "
            "out."
        ),
    )
    sites: list[Site] = Field(
        default_factory=list,
        max_length=3,
        description=(
            "Search only these. dice has technology jobs, talent has every trade and himalayas has "
            "remote jobs. All that fit are searched by default."
        ),
    )
    direct_only: bool = Field(
        default=True, description="Leave out recruiters and staffing firms that say so."
    )
    page: int = Field(default=1, ge=1, le=20, description="Further ads of the same search.")

    @model_validator(mode="after")
    def _something(self) -> EmployersHiring:
        if not (self.role or self.product):
            raise ValueError("Give role, product or both")
        return self

    def words(self) -> str:
        return " ".join(filter(None, (self.product, self.role)))


@dataclass(slots=True)
class _Ad:
    site: str
    company: str
    title: str
    place: str
    posted: datetime | None
    url: str
    text: str
    agency: bool
    salary: str | None = None


@dataclass(slots=True)
class _Found:
    site: str
    ads: list[_Ad]
    url: str
    total: int | None


def _text(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, str | int) else ""


def _plain(markup: str) -> str:
    return " ".join(BeautifulSoup(markup, "html.parser").get_text(" ").split())


class JobSites:
    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def _get(self, site: str, url: str, **params: str | int) -> HttpResult:
        host = url.split("/")[2]
        page = await self._http.get(url, allowed_hosts=(host,), params=params)
        ensure_success(page, provider=_NAMES[site])
        return page

    async def dice(self, options: EmployersHiring) -> _Found:
        page = await self._get(
            "dice",
            "https://www.dice.com/jobs",
            q=options.words(),
            location=options.location or "United States",
            page=options.page,
        )
        try:
            data = "".join(json.loads(f'"{part}"') for part in _FLIGHT.findall(page.text))
            start = data.index('{"jobList":')
            jobs = as_object(as_object(json.JSONDecoder().raw_decode(data, start)[0])["jobList"])
        except (ValueError, KeyError) as exc:
            raise UpstreamError("The Dice page no longer holds its list of ads") from exc
        ads = []
        for row in map(as_object, as_list(jobs.get("data"), context="Dice ads")):
            place = as_object(row.get("jobLocation") or {})
            ads.append(
                _Ad(
                    "dice",
                    _text(row.get("companyName")),
                    _text(row.get("title")),
                    _text(place.get("displayName")) or ("Remote" if row.get("isRemote") else ""),
                    parse_datetime(row.get("postedDate")),
                    _text(row.get("detailsPageUrl")),
                    _text(row.get("summary")),
                    _text(row.get("employerType")).casefold() in ("recruiter", "third party"),
                    _text(row.get("salary")) or None,
                )
            )
        total = as_object(jobs.get("meta") or {}).get("totalResults")
        return _Found("dice", ads, page.url, total if isinstance(total, int) else None)

    async def talent(self, options: EmployersHiring) -> _Found:
        page = await self._get(
            "talent",
            "https://www.talent.com/jobs",
            k=options.words(),
            l=options.location or "United States",
            p=options.page,
        )
        soup = BeautifulSoup(page.text, "html.parser")
        ads = []
        for card in soup.select("[data-new-id]"):
            part = {
                name: _text(found.get_text(" ")) if (found := card.select_one(css)) else ""
                for name, css in (
                    ("title", "h2"),
                    ("company", "[class*=JobCard_company]"),
                    ("place", "[class*=JobCard_location]"),
                    ("text", "[class*=JobCard_snippet]"),
                )
            }
            if not part["title"] or not card.select_one("article"):
                raise UpstreamError("The Talent.com page no longer holds its list of ads")
            time = card.find("time")
            ads.append(
                _Ad(
                    "talent",
                    part["company"],
                    part["title"],
                    part["place"],
                    parse_datetime(_text(time.get("datetime"))) if isinstance(time, Tag) else None,
                    urljoin(page.url, f"/view?id={card['data-new-id']}"),
                    part["text"].removesuffix("Show more").strip(),
                    False,
                )
            )
        if not ads and "No results for" not in soup.get_text(" "):
            raise UpstreamError("The Talent.com page no longer holds its list of ads")
        return _Found("talent", ads, page.url, None)

    async def himalayas(self, options: EmployersHiring) -> _Found:
        page = await self._get(
            "himalayas",
            "https://himalayas.app/jobs/api/search",
            q=options.words(),
            country="US",
            page=options.page,
        )
        reply = as_object(page.json(), context="Himalayas ads")
        ads = []
        for row in map(as_object, as_list(reply.get("jobs"), context="Himalayas ads")):
            posted = row.get("pubDate")
            places = [_text(each) for each in as_list(row.get("locationRestrictions") or [])]
            ads.append(
                _Ad(
                    "himalayas",
                    _text(row.get("companyName")),
                    _text(row.get("title")),
                    f"Remote, {', '.join(places)}" if places else "Remote",
                    datetime.fromtimestamp(posted, UTC) if isinstance(posted, int) else None,
                    _text(row.get("guid")) or _text(row.get("applicationLink")),
                    _plain(_text(row.get("description"))),
                    False,
                )
            )
        total = reply.get("totalCount")
        return _Found("himalayas", ads, page.url, total if isinstance(total, int) else None)

    async def search(self, options: EmployersHiring) -> AdapterResult:
        sites: list[str] = list(options.sites) or (
            ["dice", "talent"] if options.location else ["dice", "talent", "himalayas"]
        )
        replies = await asyncio.gather(
            *(getattr(self, site)(options) for site in sites), return_exceptions=True
        )
        read: list[_Found] = []
        silent: list[str] = []
        errors: list[PergamonError] = []
        for site, reply in zip(sites, replies, strict=True):
            if isinstance(reply, PergamonError):
                errors.append(reply)
                silent.append(f"{_NAMES[site]} did not answer: {reply.message}.")
            elif isinstance(reply, BaseException):
                raise reply
            else:
                read.append(cast(_Found, reply))
        note_errors(errors)
        if not read:
            raise errors[0]
        result = self._answer(options, sites, read, silent)
        result.partial = bool(silent)
        return result

    def _answer(
        self,
        options: EmployersHiring,
        sites: list[str],
        read: list[_Found],
        silent: list[str],
    ) -> AdapterResult:
        named = (
            re.compile(rf"(?<!\w){re.escape(options.product)}(?!\w)", re.I)
            if options.product
            else None
        )
        # The sites also offer jobs that are only alike. Technician alone would not mean diesel.
        *first, last = re.findall(r"\w+", (options.role or "").casefold()) or [""]
        wanted = [word[:6] for word in first or [last] if word]
        without, other_roles, agencies, nameless = 0, 0, 0, 0
        employers: dict[str, list[tuple[_Ad, str]]] = {}
        for ad in (ad for found in read for ad in found.ads):
            quote = _quote(f"{ad.title}. {ad.text}", named) if named else ad.text[:200]
            if named and not quote:
                without += 1
            elif not all(word in f"{ad.title} {ad.text}".casefold() for word in wanted):
                other_roles += 1
            elif not ad.company:
                nameless += 1
            elif options.direct_only and (ad.agency or _AGENCY.search(ad.company)):
                agencies += 1
            else:
                key = re.sub(r"\W+|\b(?:inc|llc|corp|ltd|co)\b", "", ad.company.casefold())
                employers.setdefault(key or ad.company, []).append((ad, quote))
        rows: list[JsonValue] = []
        jobs: list[JobPosting] = []
        # The sites add jobs far away. Those come last and are counted.
        there = {
            id(ad): not options.location or _in_place(options.location, ad.place)
            for ads in employers.values()
            for ad, _ in ads
        }
        elsewhere = sum(not each for each in there.values())
        for ads in employers.values():
            ads.sort(key=lambda each: not there[id(each[0])])
        ranked = sorted(employers.values(), key=lambda ads: -len(ads))
        for ads in sorted(ranked, key=lambda ads: not there[id(ads[0][0])]):
            shown = [
                {
                    "title": ad.title,
                    "location": ad.place or None,
                    "posted": ad.posted.date().isoformat() if ad.posted else None,
                    "salary": ad.salary,
                    "says": quote or None,
                    "link": ad.url,
                    "site": _NAMES[ad.site],
                }
                for ad, quote in ads
            ]
            rows.append(
                cast(JsonValue, {"company": ads[0][0].company, "ads": len(ads), "jobs": shown[:5]})
            )
            for ad, quote in ads:
                jobs.append(
                    JobPosting(
                        id=f"job-ad-tools:{ad.site}:{ad.url.rsplit('/', 1)[-1]}",
                        provider="job-ad-tools",
                        title=ad.title,
                        url=ad.url,
                        organization=ad.company,
                        locations=[ad.place] if ad.place else [],
                        posted_at=ad.posted,
                        attributes={"says": quote, "site": _NAMES[ad.site]},
                    )
                )
        full = any(len(found.ads) >= 20 for found in read)
        left = [
            f"{without} do not show the name {options.product} in the text that the site gives",
            f"{other_roles} are for other jobs",
            f"{agencies} are from recruiters",
            f"{nameless} name no employer",
        ]
        left = [each for each in left if not each.startswith("0 ")]
        note = [
            f"Searched {', '.join(f'{_NAMES[site]} ({_COVERS[site]})' for site in sites)}.",
            f"Ads left out: {', '.join(left)}." if left else "",
            f"Ads that name another place than {options.location}, near or far: {elsewhere}. They "
            "come last, so check their location."
            if elsewhere
            else "",
            *silent,
            "These sites do not hold every ad, so a company that is missing may still be hiring. "
            "An ad shows what the employer asks for. It does not prove that the product is in use.",
            f"Set page to {options.page + 1} for more ads." if full else "",
        ]
        return AdapterResult(
            data={
                "role": options.role,
                "product": options.product,
                "location": options.location,
                "employers": rows,
                "count": len(rows),
                "ads_found": {_NAMES[found.site]: found.total for found in read if found.total},
                "note": " ".join(filter(None, note)),
            },
            source_urls=[found.url for found in read],
            primitives=list(jobs),
            page=Page(next_cursor=str(options.page + 1) if full else None, total=None),
        )


def _in_place(asked: str, place: str) -> bool:
    """Whether an ad's place names the asked city, or the asked state when no city is given."""
    first = asked.split(",")[0].strip().casefold()
    names = {part.strip().casefold() for part in place.split(",")}
    state = {
        name: code.casefold()
        for name, code in US_STATES.items()
        if first in (name, code.casefold())
    }
    return bool(names & {first, *state, *state.values()})


def _quote(text: str, named: re.Pattern[str]) -> str:
    """The words around the name, cut at the ends of the sentence."""
    found = named.search(text)
    if found is None:
        return ""
    before = re.split(r"(?<=[.!?;])\s", text[max(0, found.start() - 160) : found.start()])[-1]
    after = re.split(r"(?<=[.!?;])\s", text[found.end() : found.end() + 160])[0]
    return f"{before}{found[0]}{after}".strip()
