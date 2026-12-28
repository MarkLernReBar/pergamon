"""Public job boards on SuccessFactors, Teamtailor, JazzHR, CareerPlug, Paycom and Avature.

SuccessFactors and Avature stand behind the own careers address of many large companies. The
others serve contractors, franchises, agencies and small plants. Each shows its ads to every
visitor.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from html import unescape
from time import monotonic
from urllib.parse import quote, urljoin, urlsplit
from xml.etree.ElementTree import Element

from bs4 import BeautifulSoup, Tag
from defusedxml import ElementTree
from pydantic import JsonValue

from pergamon.contracts import Page
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_unread
from pergamon.providers.hosted_boards import (
    HOSTED,
    HostedBoard,
    Jobs,
    _job,
    _reply,
    _text,
    hosted_address,
)
from pergamon.providers.utils import as_list, as_object

_HOST = r"[a-z0-9-]+(?:\.[a-z0-9-]+)+"
_AVATURE_AD = re.compile(r"/JobDetail(?:/(?:[^/?#]+/)?|\?jobId=)(\d+)(?:[?#]|$)")


def _feed(page: HttpResult, name: str) -> list[Element]:
    try:
        root = ElementTree.fromstring(page.content)
    except ElementTree.ParseError as exc:
        raise UpstreamError(f"The {name} feed could not be read") from exc
    channel = root.find("channel")
    if root.tag != "rss" or channel is None:
        raise UpstreamError(f"The {name} feed no longer holds its list of ads")
    return list(channel.findall("item"))


def _posting(page: HttpResult, name: str) -> dict[str, JsonValue]:
    """The JobPosting block that a page of one ad carries for search engines."""
    for script in BeautifulSoup(page.text, "html.parser").find_all(
        "script", type="application/ld+json"
    ):
        try:
            block = json.loads(script.get_text(), strict=False)
        except ValueError:
            continue
        if isinstance(block, dict) and block.get("@type") == "JobPosting":
            return as_object(block)
    raise UpstreamError(f"A {name} ad could not be read")


def _day(value: object) -> str | None:
    """A date as feeds and pages write it, such as Thu, 24 Dec 2026 8:00:00 GMT or Dec 24, 2026."""
    text = _text(value)
    found = re.search(r"\b(\d{1,2}) ([A-Z][a-z]{2})[a-z]* (\d{4})\b", text)
    parts = (found[1], found[2], found[3]) if found else None
    if parts is None and (
        found := re.search(r"\b([A-Z][a-z]{2})[a-z]* (\d{1,2})\b.* (\d{4})\b", text)
    ):
        parts = found[2], found[1], found[3]
    if parts is None:
        return None
    try:
        return datetime.strptime(" ".join(parts), "%d %b %Y").date().isoformat()
    except ValueError:
        return None


def _place(ad: dict[str, JsonValue]) -> str:
    places = ad.get("jobLocation") or []
    found = []
    for place in places if isinstance(places, list) else [places]:
        address = as_object(as_object(place).get("address") or {})
        parts = (address.get("addressLocality"), address.get("addressRegion"))
        found.append(", ".join(filter(None, map(_text, parts))))
    return "; ".join(filter(None, found))


def _more(listed: Jobs) -> Jobs:
    """The same ads, marked as a part of a list whose length is not known."""
    listed[1].page = Page(next_cursor=str(len(listed[0])), total=None)
    return listed


_FEED_ADS = 20  # The most that a feed of SuccessFactors holds.


class SuccessFactorsBoard(HostedBoard):
    """The careers site that SAP builds at the company's own address, such as jobs.example.com."""

    name = "SuccessFactors"
    account_form = "the careers host of the company, such as careers.example.com"
    account = re.compile(_HOST, re.I)
    page_size = 25
    searches = True
    whole = True

    async def _get(self, account: str, path: str, **params: str | int) -> HttpResult:
        self.match(account)
        host = account.lower()
        page = await self._http.get(f"https://{host}{path}", allowed_hosts=(host,), params=params)
        if page.status_code == 404:
            raise ResourceNotFound(f"No SuccessFactors page at {host}{path}")
        ensure_success(page, provider="SuccessFactors")
        return page

    async def _found(self, account: str, words: str) -> Jobs:
        """The feed of a search holds the newest twenty ads that fit, with their whole text."""
        plain = re.sub(r'[()"&]+', " ", words).strip()
        page = await self._get(
            account,
            "/services/rss/job/",
            locale="en_US",
            **({"keywords": f"({plain})"} if plain else {}),
        )
        jobs = []
        for item in _feed(page, "SuccessFactors"):
            title = _text(item.findtext("title"))
            named = re.fullmatch(r"(.+?)\s*\(([^()]*)\)", title)
            url = (item.findtext("link") or "").strip().split("?")[0]
            if item.findtext("guid") == "0":  # A search without a result has one item that says so.
                continue
            jobs.append(
                _job(
                    "successfactors",
                    urlsplit(url).path,
                    named[1] if named else title,
                    url,
                    place=named[2] if named else "",
                    posted=_day(item.findtext("pubDate")),
                    description=item.findtext("description"),
                )
            )
        return _reply(jobs, page, len(jobs))

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        if words:
            return await self._found(account, words)
        page = await self._get(account, "/search/", q="", startrow=offset)
        soup = BeautifulSoup(page.text, "html.parser")
        rows: dict[str, tuple[str, Tag]] = {}
        for link in soup.select("a.jobTitle-link[href]"):
            path = urlsplit(urljoin(page.url, str(link["href"]))).path
            around = link.find_parent(class_=re.compile("data-row|job-tile")) or link
            rows.setdefault(path, (_text(link.get_text()), around))
        listed = soup.find(id=re.compile("^(?:searchresults|job-tile-list|noresults)$"))
        if not rows and listed is None:  # Some companies draw the list by script.
            fed = await self._found(account, "")
            if board_behind(page.text, account.lower()) is None:
                # Some other page came, such as a notice. An empty feed then proves nothing.
                if not fed[0]:
                    raise UpstreamError("The SuccessFactors site did not show its list of ads")
                note_unread()
                return _more(fed)
            return _more(fed) if len(fed[0]) >= _FEED_ADS else fed
        jobs = []
        for path, (title, row) in rows.items():
            seen = {
                part: _text(found.get_text(" "))
                for part in ("Location", "Date", "Department")
                if (found := row.select_one(f".job{part}, [id$=section-{part.lower()}-value]"))
            }
            jobs.append(
                _job(
                    "successfactors",
                    path,
                    title,
                    urljoin(page.url, path),
                    place=seen.get("Location"),
                    posted=_day(seen.get("Date")),
                    department=seen.get("Department"),
                )
            )
        label = soup.find(class_="paginationLabel")
        counts = re.findall(r"\d[\d,.]*", label.get_text() if label else "")
        count = counts[-1] if counts else listed.get("aria-rowcount") if listed else None
        total = int(re.sub(r"\D", "", str(count)) or 0) if count else None
        listed_ads = _reply(jobs, page, total)
        return _more(listed_ads) if total is None and len(jobs) >= self.page_size else listed_ads

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._get(account, number)
        soup = BeautifulSoup(page.text, "html.parser")
        text = soup.find(itemprop="description")
        title = soup.find("meta", property="og:title") or soup.find(itemprop="title")
        if text is None or not isinstance(title, Tag):
            raise ResourceNotFound(f"SuccessFactors ad not found: {number}")

        def said(name: str) -> str:
            found = soup.find(itemprop=name)
            return _text(found.get("content")) if isinstance(found, Tag) else ""

        job = _job(
            "successfactors",
            number,
            _text(title.get("content")) or _text(title.get_text()),
            page.url,
            place=", ".join(filter(None, (said("addressLocality"), said("addressRegion")))),
            posted=_day(said("datePosted")),
            company=said("hiringOrganization"),
            description=str(text),
        )
        return _reply([job], page)


class TeamtailorBoard(HostedBoard):
    name = "Teamtailor"
    account_form = "the part before .teamtailor.com, such as acme or acme.na"
    account = re.compile(r"[a-z0-9-]+(?:\.(?:na|eu|au|ap))?", re.I)
    page_size = 100
    whole = True

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        self.match(account)
        host = f"{account.lower()}.teamtailor.com"
        page = await self._http.get(
            f"https://{host}/jobs.rss",
            allowed_hosts=(host,),
            params={"per_page": self.page_size, "page": offset // self.page_size + 1},
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"Teamtailor has no job board {account}")
        ensure_success(page, provider="Teamtailor")
        jobs = []
        for item in _feed(page, "Teamtailor"):
            own = {each.tag.rpartition("}")[2]: each for each in item}
            url = (item.findtext("link") or "").strip()
            number = re.search(r"/jobs/(\d+)", url)
            places = [
                ", ".join(
                    filter(
                        None,
                        (
                            _text(part.text)
                            for part in place
                            if part.tag.rpartition("}")[2] in ("city", "country")
                        ),
                    )
                )
                for place in own.get("locations", ())
            ]
            department = own.get("department")
            jobs.append(
                _job(
                    "teamtailor",
                    number[1] if number else "",
                    _text(item.findtext("title")),
                    url,
                    place="; ".join(filter(None, places)),
                    posted=_day(item.findtext("pubDate")),
                    department=_text(department.text) if department is not None else "",
                    description=item.findtext("description"),
                )
            )
        return _reply(jobs, page)  # The feed gives no count.

    async def job(self, account: str, number: str) -> Jobs:
        for page in range(5):
            jobs, result = await self.jobs(account, offset=page * self.page_size)
            if found := [job for job in jobs if job.attributes["id"] == number]:
                return found, result
            if len(jobs) < self.page_size:
                break
        raise ResourceNotFound(f"Teamtailor ad not found: {number}")


class JazzBoard(HostedBoard):
    name = "JazzHR"
    account_form = "the part before .applytojob.com"
    account = re.compile(r"[a-z0-9-]+", re.I)
    page_size = 100_000  # The page holds every ad.

    async def _get(self, account: str, path: str) -> HttpResult:
        self.match(account)
        host = f"{account.lower()}.applytojob.com"
        page = await self._http.get(
            f"https://{host}/apply{path}", allowed_hosts=(host, "www.jazzhr.com")
        )
        # An unknown name leads to the page of the vendor, and a closed ad to the list.
        if page.status_code == 404 or urlsplit(page.url).hostname != host:
            raise ResourceNotFound(f"JazzHR has no job board {account}")
        ensure_success(page, provider="JazzHR")
        return page

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        page = await self._get(account, "")
        soup = BeautifulSoup(page.text, "html.parser")
        rows: dict[str, JsonValue] = {}
        jobs = []
        for link in soup.find_all("a", href=re.compile(r"/apply/(?!jobs/?$)[\w-]{6,}(?:/|$)")):
            url = urljoin(page.url, str(link["href"]))
            number = urlsplit(url).path.split("/")[2]
            title = _text(link.get_text())
            if number in rows or not title:
                continue
            rows[number] = title
            row = link.find_parent("li")
            place = row.find("li") if row else None
            jobs.append(
                _job(
                    "jazzhr",
                    number,
                    title,
                    url,
                    place=_text(place.get_text()) if isinstance(place, Tag) else "",
                )
            )
        if not jobs and "Career Page" not in page.text and "current openings" not in page.text:
            raise UpstreamError("The JazzHR board no longer holds its list of ads")
        return _reply(jobs, page, len(jobs))

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._get(account, f"/{number}")
        try:
            ad = _posting(page, "JazzHR")
        except UpstreamError:  # Some ads have no block for search engines.
            soup = BeautifulSoup(page.text, "html.parser")
            title, text = soup.select_one(".job-header h2"), soup.find(id="job-description")
            if title is None or text is None:
                raise
            place = soup.select_one(".job-header [title=Location]")
            job = _job(
                "jazzhr",
                number,
                _text(title.get_text()),
                page.url,
                description=str(text),
                place=_text(place.get_text()) if place else "",
            )
            return _reply([job], page)
        job = _job(
            "jazzhr",
            number,
            unescape(_text(ad.get("title"))),
            page.url,
            company=unescape(_text(as_object(ad.get("hiringOrganization") or {}).get("name"))),
            description=ad.get("description"),
            place=_place(ad),
            posted=ad.get("datePosted"),
        )
        return _reply([job], page)


class CareerPlugBoard(HostedBoard):
    name = "CareerPlug"
    account_form = "the part before .careerplug.com"
    account = re.compile(r"[a-z0-9-]+", re.I)
    page_size = 30

    async def _get(self, account: str, path: str, **params: int) -> HttpResult:
        self.match(account)
        host = f"{account.lower()}.careerplug.com"
        page = await self._http.get(
            f"https://{host}/jobs{path}", allowed_hosts=("*.careerplug.com",), params=params
        )
        if page.status_code == 404 or urlsplit(page.url).hostname != host:
            raise ResourceNotFound(f"CareerPlug has no {'ad' if path else 'job board'} {account}")
        ensure_success(page, provider="CareerPlug")
        return page

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        page = await self._get(account, "", page=offset // self.page_size + 1)
        soup = BeautifulSoup(page.text, "html.parser")
        if soup.find(id="job_table") is None:
            raise UpstreamError("The CareerPlug board no longer holds its list of ads")
        jobs = []
        for link in soup.find_all("a", href=re.compile(r"^/jobs/\d+$")):
            name = link.select_one(".name")
            place, posted = (
                link.select_one(f".{part}") for part in ("job-location", "job-post-date")
            )
            day = re.search(r"(\d\d)-(\d\d)-(\d\d)$", _text(posted.get_text()) if posted else "")
            jobs.append(
                _job(
                    "careerplug",
                    str(link["href"]).rsplit("/", 1)[1],
                    _text(name.get_text()) if name else _text(link.get_text()),
                    urljoin(page.url, str(link["href"])),
                    place=_text(place.get_text()).removeprefix("Location: ") if place else "",
                    posted=f"20{day[3]}-{day[1]}-{day[2]}" if day else None,
                )
            )
        return _reply(jobs, page)  # The page gives no count.

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._get(account, f"/{number}")
        ad = _posting(page, "CareerPlug")
        text = _text(ad.get("description"))
        job = _job(
            "careerplug",
            number,
            unescape(_text(ad.get("title"))),
            page.url,
            company=unescape(_text(as_object(ad.get("hiringOrganization") or {}).get("name"))),
            description=unescape(text),
            place=_place(ad),
            posted=ad.get("datePosted"),
        )
        return _reply([job], page)


class PaycomBoard(HostedBoard):
    """The portal page gives every visitor a pass, and its list is read with that pass."""

    name = "Paycom"
    account_form = "the 32-character code in paycomonline.net/v4/ats/web.php/portal/CODE"
    account = re.compile(r"[0-9A-F]{32}", re.I)
    page_size = 100
    _portal = "https://www.paycomonline.net/v4/ats/web.php/portal"

    def __init__(self, http: HttpGateway) -> None:
        super().__init__(http)
        self._passes: dict[str, tuple[float, str, str]] = {}

    async def _pass(self, account: str) -> tuple[str, str]:
        self.match(account)
        code = account.upper()
        known = self._passes.get(code)
        if known and monotonic() - known[0] < 600:
            return known[1], known[2]
        page = await self._http.get(
            f"{self._portal}/{code}/career-page",
            allowed_hosts=("www.paycomonline.net", "*.paycomonline.net"),
        )
        ensure_success(page, provider="Paycom")
        mark = "configsFromHost = "
        start = page.text.find(mark)
        if start < 0:
            raise ResourceNotFound(f"Paycom has no job board {account}")
        try:
            config = as_object(json.JSONDecoder().raw_decode(page.text, start + len(mark))[0])
            root = as_object(json.loads(str(config.get("libConfig")))).get(
                "atsPortalMantleServiceUrl"
            )
        except ValueError as exc:
            raise UpstreamError("The Paycom board no longer says where its ads are") from exc
        token = config.get("sessionJWT")
        address = urlsplit(root if isinstance(root, str) else "")
        safe = (address.hostname or "").endswith(".paycomonline.net")
        if not isinstance(token, str) or address.scheme != "https" or not safe:
            raise UpstreamError("The Paycom board no longer says where its ads are")
        if len(self._passes) > 50:
            self._passes.clear()
        self._passes[code] = monotonic(), f"https://{address.hostname}/api/ats", token
        return self._passes[code][1:]

    def _address(self, account: str, number: str) -> str:
        return f"{self._portal}/{account.upper()}/jobs/{number}"

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        root, token = await self._pass(account)
        none: list[JsonValue] = []
        lists = (
            "workEnvironments positionTypes educationLevels categories travelTypes shiftTypes "
            "otherFilters"
        ).split()
        page = await self._http.post_json(
            f"{root}/job-posting-previews/search",
            allowed_hosts=("*.paycomonline.net",),
            headers={"Authorization": token},
            json_body={
                "skip": offset,
                "take": self.page_size,
                "filtersForQuery": {
                    **dict.fromkeys(lists, none),
                    "distanceFrom": 0,
                    "keywordSearchText": words,
                    "location": "",
                    "sortOption": "",
                },
            },
        )
        ensure_success(page, provider="Paycom")
        reply = as_object(page.json(), context="Paycom ads")
        total = reply.get("jobPostingPreviewsCount")
        jobs = []
        for row in map(as_object, as_list(reply.get("jobPostingPreviews"), context="Paycom ads")):
            number = _text(row.get("jobId"))
            jobs.append(
                _job(
                    "paycom",
                    number,
                    _text(row.get("jobTitle")),
                    self._address(account, number),
                    place=row.get("locations") or row.get("remoteType"),
                    posted=row.get("postedOn") or None,
                )
            )
        return _reply(jobs, page, total if isinstance(total, int) else None)

    async def job(self, account: str, number: str) -> Jobs:
        root, token = await self._pass(account)
        page = await self._http.get(
            f"{root}/job-postings/{number}",
            allowed_hosts=("*.paycomonline.net",),
            headers={"Authorization": token},
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"Paycom ad not found: {number}")
        ensure_success(page, provider="Paycom")
        ad = as_object(as_object(page.json(), context="Paycom ad").get("jobPosting"))
        texts = [ad.get("description"), ad.get("qualifications")]
        job = _job(
            "paycom",
            number,
            _text(ad.get("jobTitle")),
            self._address(account, number),
            description="\n".join(text for text in texts if isinstance(text, str)),
            department=_text(ad.get("jobCategory")),
            place=ad.get("location") or ad.get("remoteType"),
            posted=ad.get("startDate") or None,
        )
        return _reply([job], page)


class AvatureBoard(HostedBoard):
    """A careers portal on Avature, at its own address or at the company's.

    Each company sets how many ads a page of the list holds and whether it shows their count. The
    feed of a search holds the twenty ads that come first, whatever number is asked for.
    """

    name = "Avature"
    account_form = "the host and portal in its address, such as acme.avature.net/careers"
    account = re.compile(rf"({_HOST})/([\w-]+)", re.I)
    page_size = 1  # A page can hold any number of ads. The rest is found by searching.
    searches = True

    async def _get(self, account: str, path: str) -> HttpResult:
        found = self.match(account)
        host = found[1].lower()
        page = await self._http.get(f"https://{host}/{found[2]}/{path}", allowed_hosts=(host,))
        # An ad that has closed and a portal that does not exist lead to a page that says so.
        if page.status_code == 404 or urlsplit(page.url).path.endswith("/Error"):
            raise ResourceNotFound(f"Avature has no {path.split('?')[0]} at {host}/{found[2]}")
        ensure_success(page, provider="Avature")
        return page

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        jobs = []
        if words:
            plain = " ".join(re.findall(r"[\w.+#-]+", words))
            page = await self._get(account, f"SearchJobs/{quote(plain)}/feed/")
            for item in _feed(page, "Avature"):
                url = (item.findtext("link") or "").strip()
                place = re.sub(r"\s*- \d+$", "", _text(item.findtext("description")))
                jobs.append(
                    _job(
                        "avature",
                        urlsplit(url).path.rsplit("/", 1)[-1],
                        _text(unescape(item.findtext("title") or "")),
                        url,
                        place=_text(unescape(place)),
                        posted=_day(item.findtext("pubDate")),
                    )
                )
            return _reply(jobs, page, len(jobs))
        page = await self._get(account, f"SearchJobs/?jobOffset={offset}")
        soup = BeautifulSoup(page.text, "html.parser")
        rows: dict[str, tuple[str, str, str]] = {}
        for link in soup.find_all("a", href=_AVATURE_AD):
            url = urljoin(page.url, str(link["href"]))
            number = _AVATURE_AD.search(url)
            card = link.find_parent("article") or link
            heading = card.select_one("[class*=title]")
            title = _text(link.get_text()) if link.find_parent(re.compile("^h[1-6]$")) else ""
            title = title or _text(heading.get_text() if heading else link.get_text())
            spot = card.select_one("[class*=location]")
            if number and title:
                rows.setdefault(number[1], (title, url, _text(spot.get_text()) if spot else ""))
        counted = soup.select_one("[aria-label$=' results'], [aria-label$=' result']")
        count = re.sub(r"\D", "", str(counted["aria-label"])) if counted else ""
        if not rows and "avature.portal" not in page.text:
            raise UpstreamError("The Avature board no longer holds its list of ads")
        jobs = [
            _job("avature", number, title, url, place=place)
            for number, (title, url, place) in rows.items()
        ]
        listed, result = _reply(jobs, page, int(count) if count else None)
        offsets = [
            int(found[1])
            for link in soup.find_all("a", href=True)
            if (found := re.search(r"[?&]jobOffset=(\d+)", str(link["href"])))
        ]
        if not count and max(offsets, default=0) > offset:
            result.page = Page(next_cursor=str(offset + len(jobs)), total=None)
        return listed, result

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._get(account, f"JobDetail/{number}")
        soup = BeautifulSoup(page.text, "html.parser")
        title = soup.find("meta", property="og:title")
        text = soup.find("main") or soup.find(class_=re.compile(r"^main\b"))
        if not isinstance(title, Tag) or not isinstance(text, Tag):
            raise UpstreamError("An Avature ad could not be read")
        said = {}
        for label in text.select(".article__content__view__field__label"):
            value = label.find_next_sibling(class_="article__content__view__field__value")
            if value is not None:
                said[_text(label.get_text()).casefold().rstrip(":")] = _text(value.get_text(" "))
        for part in text.select("aside, script, style, form, .share, .article--actions"):
            part.decompose()
        job = _job(
            "avature",
            number,
            _text(unescape(str(title.get("content") or ""))),
            page.url,
            company=said.get("company"),
            place=said.get("location") or said.get("location(s)") or said.get("locations"),
            description=str(text),
        )
        return _reply([job], page)


BOARDS: dict[str, type[HostedBoard]] = {
    **HOSTED,
    "successfactors": SuccessFactorsBoard,
    "teamtailor": TeamtailorBoard,
    "jazzhr": JazzBoard,
    "careerplug": CareerPlugBoard,
    "paycom": PaycomBoard,
    "avature": AvatureBoard,
}
_SHARED = frozenset("www app api go help support career-site jobs apply info blog".split())
_LANGUAGE = re.compile(r"[a-z]{2}(?:_[A-Z]{2})?")
# Companies also keep forms on Avature, for events or for people to stay in touch. None lists ads.
_SIGN_UP = re.compile(
    r"/[\w-]*(?:event|communit|subscri|survey|referral|registr|alumni|onboard|talentnetwork)", re.I
)
_PORTAL = re.compile(r"avature\.portal\.urlPath\"\s+content=\"([\w-]+)\"")
_ENDINGS = {
    ".teamtailor.com": "teamtailor",
    ".applytojob.com": "jazzhr",
    ".careerplug.com": "careerplug",
}


def avature_account(address: str) -> str:
    """Host and portal of a pasted address, which can stand at the company's own host."""
    parts = urlsplit(address if "://" in address else f"https://{address}")
    path = [part for part in parts.path.split("/") if part and not _LANGUAGE.fullmatch(part)]
    return "/".join(((parts.hostname or "").lower(), *path[:1]))


def board_address(
    host: str, path: list[str], query: dict[str, list[str]]
) -> tuple[str, str] | None:
    """The board and account in an address of one of these systems, or nothing."""
    for ending, board in _ENDINGS.items():
        name = host.removesuffix(ending)
        if name != host:
            fits = name not in _SHARED and BOARDS[board].account.fullmatch(name)
            return (board, name) if fits else None
    if host == "paycomonline.net" or host.endswith(".paycomonline.net"):
        codes = [*path, *query.get("clientkey", [])]
        code = next((part for part in codes if PaycomBoard.account.fullmatch(part)), None)
        return ("paycom", code.upper()) if code else None
    if host.endswith(".avature.net"):
        account = avature_account("/".join((host, *path)))
        if not AvatureBoard.account.fullmatch(account) or _SIGN_UP.search(account):
            return None
        return "avature", account
    return hosted_address(host, path, query)


def board_behind(text: str, host: str) -> tuple[str, str] | None:
    """The system that draws a careers page at the company's own address."""
    # Each careers site of SuccessFactors loads its style and its scripts from these places.
    if "rmkcdn.successfactors.com" in text or re.search(r"/platform/(?:js|css)/j2w/", text):
        return "successfactors", host
    # A portal of Avature describes itself to its own scripts.
    if "avature.portal.id" in text and (portal := _PORTAL.search(text)):
        return "avature", f"{host}/{portal[1]}"
    return None
