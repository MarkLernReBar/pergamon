"""The public job board of a company, found from its own website.

A careers page links to the board or loads it in a frame or script. A large employer often has a
careers site of its own, and there the board shows only in the page source or behind the apply
button of one ad. The visit starts at the home page, follows the careers link, opens the list and
then one ad, and stops at the first board. It is made by the reader of ``company_sites``, which
waits between pages, keeps to one site and stops at a refusal.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html import unescape
from urllib.parse import urlsplit

from pydantic import JsonValue

from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, HttpResult
from pergamon.providers.company_sites import (
    _DEAD,
    _DOMAIN,
    _FILE,
    _NOT_NOW,
    _REASONS,
    _SHARED_SITES,
    _host_of,
    _Link,
    _Page,
    _Reader,
    _same_site,
    _Unread,
)
from pergamon.providers.page_boards import board_behind

_PAGES = 7
# What a link to the careers page says, best first.
_CAREERS = (
    re.compile(
        r"\b(?:open|current|available|view|see|search|browse|all|our)\b.{0,20}"
        r"\b(?:positions?|jobs?|roles?|openings?|vacanc\w+|opportunit\w+)\b",
        re.I,
    ),
    re.compile(r"\b(?:careers?|jobs?|openings?|vacanc(?:y|ies)|positions?)\b", re.I),
    re.compile(
        r"\b(?:join (?:us|our team|the team)|work (?:with|for|at) \w+|we.?re hiring|"
        r"employment|recruit(?:ing|ment)|karriere|carri[eè]res?|recrutement)\b",
        re.I,
    ),
)
_NOT_CAREERS = re.compile(
    r"\b(?:blog|news|press|stor(?:y|ies)|customers?|case[- ]stud\w+|privacy|podcast|benefits|"
    r"articles?|resources?|events?|login|log in|sign in|career[- ]?(?:advice|center|services))\b",
    re.I,
)
# Systems whose public pages no reader covers. Naming one tells the user where the ads are.
_OTHER_SYSTEMS = (
    (r"\.icims\.com$", "iCIMS"),
    (r"(?:^|\.)recruiting\.paylocity\.com$", "Paylocity (no board address)"),
    (
        r"(?:^|\.)(?:recruiting\d*\.ultipro\.(?:com|ca)|recruiting\.ukg\.net)$",
        "UKG (no board address)",
    ),
    (r"(?:^|\.)ats\.rippling\.com$", "Rippling"),
    (r"(?:^|\.)jobvite\.com$", "Jobvite"),
    (r"(?:^|\.)(?:workforcenow|recruiting|myjobs|recruiting2?)\.adp\.com$", "ADP"),
    (r"(?:^|\.)(?:taleo\.net)$", "Oracle Taleo"),
    (r"\.oraclecloud\.com$", "Oracle Recruiting"),
    (r"(?:^|\.)(?:successfactors\.(?:com|eu)|jobs2web\.com|sapsf\.(?:com|eu))$", "SuccessFactors"),
    (r"(?:^|\.)dayforcehcm\.com$", "Dayforce"),
    (r"(?:^|\.)paycor(?:ats)?\.com$|(?:^|\.)newton\.newtonsoftware\.com$", "Paycor"),
    (r"(?:^|\.)eightfold\.ai$", "Eightfold"),
    (r"(?:^|\.)avature\.net$", "Avature"),
    (r"(?:^|\.)recruitee\.com$", "Recruitee"),
    (r"(?:^|\.)personio\.(?:com|de)$", "Personio"),
    (r"(?:^|\.)jobs\.gem\.com$", "Gem"),
    (r"(?:^|\.)hirebridge\.com$", "Hirebridge"),
    (r"(?:^|\.)(?:isolvedhire|applicantpro)\.com$", "isolved"),
    (r"(?:^|\.)applicantstack\.com$", "ApplicantStack"),
    (r"(?:^|\.)clearcompany\.com$", "ClearCompany"),
    (r"(?:^|\.)governmentjobs\.com$", "NEOGOV"),
    (r"(?:^|\.)(?:trinethire|hire\.trakstar)\.com$", "TriNet Hire"),
    (r"(?:^|\.)hrmdirect\.com$", "HRMDirect"),
    (r"(?:^|\.)silkroad\.com$", "SilkRoad"),
    (r"(?:^|\.)jobs\.polymer\.co$", "Polymer"),
    (r"(?:^|\.)welcometothejungle\.com$", "Welcome to the Jungle"),
    (r"(?:^|\.)workatastartup\.com$", "Work at a Startup"),
)
# Addresses in the source of a page, also inside its scripts and data.
_SOURCE_ADDRESS = re.compile(r"https?://[\w.-]+\.[a-z]{2,6}(?::443)?/[^\s\"'<>\\)]{0,300}")
_PHENOM = re.compile(r"https://[^/]+/[\w-]+/[a-z]{2}(?=/|$)")
_AD = re.compile(
    r"/(?:[\w-]*jobs?|positions?|openings?|vacanc(?:y|ies)|careers?|requisitions?|jobdetails?)/"
    r"(?:[^?#]*/)?[^/?#]*\d{4,}",
    re.I,
)
_OTHERS = tuple((re.compile(pattern), name) for pattern, name in _OTHER_SYSTEMS)


# The page answered, and this is what it says. No later read would tell more.
_ANSWERED = frozenset({"moved", "parked", "placeholder", "not_found", "script_only", "empty_page"})


@dataclass(frozen=True, slots=True)
class Board:
    board: str
    account: str
    address: str  # The link as the company gives it.
    page: str  # The page that holds it.


@dataclass(slots=True)
class FoundBoards:
    domain: str
    boards: list[Board] = field(default_factory=list)
    unsure: list[Board] = field(default_factory=list)  # The same name, and no other proof.
    others: dict[str, str] = field(default_factory=dict)  # A system no reader covers, and its link.
    pages: list[str] = field(default_factory=list)
    careers: str | None = None
    trouble: str | None = None  # Why a page that may name the board could not be read.
    passing: bool = False  # That page may answer another time.
    barred: bool = False  # Only the network here refused it.
    home: str | None = None  # Why the home page was not read.
    # Other pages that may name a board and were not read, and why.
    unread: dict[str, str] = field(default_factory=dict)
    # Boards that did not answer when they were asked for the company's name.
    silent: list[str] = field(default_factory=list)

    def note(self) -> str:
        if self.boards:
            return f"The board was found on {self.boards[0].page}."
        if self.others:
            named = ", ".join(f"{name} at {link}" for name, link in self.others.items())
            careers = f" Its careers page is {self.careers}." if self.careers else ""
            return (
                f"The company takes applications on {named}, and no list of ads can be read there."
                f"{careers}{self._left()}"
            )
        return self.note_on_site()

    def _left(self) -> str:
        why: dict[str, list[str]] = {}
        if self.home not in (None, "parked", "placeholder", "not_found"):
            why[str(self.home)] = [f"https://{self.domain}/"]
        for url, reason in self.unread.items():
            why.setdefault(reason, []).append(url[:300])
        said = ""
        for reason, urls in why.items():
            more = f" and {len(urls) - 3} more" if len(urls) > 3 else ""
            said += (
                f" {', '.join(urls[:3])}{more} {'was' if len(urls) == 1 else 'were'} not read "
                f"because {_REASONS[reason]}, so a board named there is possible."
            )
        return said

    def unknown(self, said: str) -> UpstreamError:
        """The error for a board that may stand where the read failed."""
        return UpstreamError(said) if self.passing or self.silent else UpstreamRejected(said)

    def note_on_site(self) -> str:
        if self.trouble and not self.pages:
            return f"The website {self.domain} could not be read, because {self.trouble}."
        if self.careers:
            return (
                f"The careers page {self.careers} names no known job board. The company may list "
                f"its jobs on its own page or load them by script.{self._left()}"
            )
        if self.unread or self.home:
            return f"No careers page of {self.domain} was read.{self._left()}"
        return f"No careers page was found from the home page of {self.domain}."


ReadAddress = Callable[[str], tuple[str, str]]


def site_name(text: str) -> str | None:
    """The website in a text, or nothing when the text is a company name."""
    host = "" if re.search(r"[\s@]", text) else _host_of(text)
    return host if _DOMAIN.fullmatch(host) and not _SHARED_SITES.search(host) else None


def _boards_on(page: _Page, read_address: ReadAddress, found: FoundBoards) -> None:
    for link in page.links:
        try:
            board, account = read_address(link.url)
        except InvalidOptions:
            host = _host_of(link.url)
            for pattern, name in _OTHERS:
                # A script of SuccessFactors is only a part of the page that this company built.
                if pattern.search(host) and not (link.where == "script" and "Success" in name):
                    found.others.setdefault(name, link.url[:300])
            continue
        if (board, account.casefold()) not in {
            (b.board, b.account.casefold()) for b in found.boards
        }:
            found.boards.append(Board(board, account, link.url[:300], page.url))


def _boards_in_source(
    page: _Page, source: str, read_address: ReadAddress, found: FoundBoards
) -> None:
    """Boards that a careers page names only in its scripts, its data or its apply buttons."""
    text = unescape(source)
    text = re.sub(r"\\+(?:/|u002[fF])", "/", text).replace("%3A", ":").replace("%2F", "/")
    host = urlsplit(page.url).hostname or ""
    if behind := board_behind(text, host):
        found.boards.append(Board(*behind, f"https://{host}/", page.url))
        return
    site = re.search(r"/sites/([\w-]+)", page.url) or re.search(r"\bsites/(CX_?\w*)", text)
    boards: dict[tuple[str, str], Board] = {}
    for address in dict.fromkeys(_SOURCE_ADDRESS.findall(text)):
        parts = urlsplit(address)
        if (parts.hostname or "").endswith(".oraclecloud.com") and site:
            address = f"https://{parts.hostname}/hcmUI/CandidateExperience/en/sites/{site[1]}"
        try:
            board, account = read_address(address)
        except InvalidOptions:
            for pattern, name in _OTHERS:
                if pattern.search(parts.hostname or "") and "/careers?" in address:
                    found.others.setdefault(name, address[:300])
            continue
        one = Board(board, account, address[:300], page.url)
        boards.setdefault((board, account.casefold()), one)
    found.boards += boards.values()


def _one_ad(page: _Page, root: str, seen: set[str]) -> str | None:
    """An ad on a list of ads. Its apply button leads to the board."""
    ads = [
        link.url
        for link in page.links
        if link.where == "link"
        and _same_site(_host_of(link.url), root)
        and _AD.search(urlsplit(link.url).path)
    ]
    ads = [url for url in dict.fromkeys(ads) if url.rstrip("/") not in seen]
    return ads[0] if len(ads) > 2 else None


def _next_pages(page: _Page, root: str, seen: set[str]) -> list[str]:
    ranked: dict[str, int] = {}
    for link in page.links:
        if link.where not in ("link", "frame") or not _same_site(_host_of(link.url), root):
            continue
        parts = urlsplit(link.url)
        words = re.sub(r"[-_/.+]+", " ", parts.path)
        said = f"{link.text} | {words} | {(parts.hostname or '').removesuffix(root)}"
        url = f"https://{parts.netloc.removesuffix(':80')}{parts.path or '/'}"
        url += f"?{parts.query}" if parts.query else ""
        if url.rstrip("/") in seen or _NOT_CAREERS.search(said):
            continue
        if parts.query and url.split("?")[0].rstrip("/") in {each.split("?")[0] for each in seen}:
            continue  # The same list for one team or one page.
        rank = next((n for n, pattern in enumerate(_CAREERS) if pattern.search(said)), None)
        if rank is None:
            continue
        # A short address is the list, and a long one is one job.
        ranked[url] = min(ranked.get(url, 99), rank * 10 + min(9, parts.path.count("/")))
    return sorted(ranked, key=lambda url: (ranked[url], len(url)))


class _Source(_Reader):
    """The reader of ``company_sites`` that also keeps the source of the last page."""

    source = ""
    address = ""

    async def _fetch(self, url: str) -> HttpResult:
        result = await super()._fetch(url)
        self.source, self.address = result.text, url
        return result


class _Search:
    """One walk over a company's site to its job board."""

    def __init__(
        self,
        http: HttpGateway,
        domain: str,
        read_address: ReadAddress,
        refused: dict[str, tuple[float, str]],
    ) -> None:
        self.found = FoundBoards(domain)
        self._read_address = read_address
        self._reader = _Source(http, domain, False, refused)
        self._seen: set[str] = set()
        self._queue: list[str] = []
        self._ads = 0
        self._guessed: set[str] = set()  # Addresses that no page names. Most do not exist.
        self._missed: list[str] = []  # Why pages that may name a board could not be read.
        self._shut: set[str] = set()  # Hosts that refused a page. None is asked again.

    def _take(self, page: _Page) -> None:
        """Note the boards of a page, or what to open next."""
        found, reader = self.found, self._reader
        self._seen.add(page.url.rstrip("/"))
        if page.url in found.pages:
            return
        found.pages.append(page.url)
        _boards_on(page, self._read_address, found)
        if found.boards:
            return
        if len(found.pages) > 1 or self._careers_host(page.url):
            found.careers = found.careers or page.url
            _boards_in_source(page, reader.source, self._read_address, found)
        deeper = []
        for url in _next_pages(page, reader.root, self._seen):
            if _FILE.search(urlsplit(url).path):
                found.unread[url] = "document"
            else:
                deeper.append(url)
        self._queue = [*deeper, *(url for url in self._queue if url not in deeper)]
        if "phenom" in reader.source and (start := _PHENOM.match(page.url)):
            # These sites draw the link to the list by script. The list names the board.
            listing = f"{start[0]}/search-results"
            if listing not in self._seen:
                self._queue = [listing, *(url for url in self._queue if url != listing)]
        ad = _one_ad(page, reader.root, self._seen) if self._ads < 2 else None
        if ad:
            self._ads += 1
            self._queue = [ad, *(url for url in self._queue if url != ad)]

    @staticmethod
    def _careers_host(url: str) -> bool:
        return bool(re.match(r"https://(?:www\.)?(?:[\w-]*careers?|jobs)\b", url))

    async def _open(self, url: str) -> None:
        found, reader = self.found, self._reader
        self._seen.add(url.rstrip("/"))
        try:
            page = await reader.open(url)
        except _Unread as exc:
            if exc.reason == "moved":
                # The careers address of the company may lead straight to its board.
                target = _Page(url, "", "", [], 0, "", [], None, [])
                target.links.append(_Link("link_redirect", exc.address, ""))
                _boards_on(target, self._read_address, found)
                # Or to a careers site under another name, which is still the company's own.
                host, there = _host_of(exc.address), exc.address.replace("http://", "https://", 1)
                known = there.rstrip("/") in self._seen or host in self._shut
                if not (known or found.boards or found.others or _SHARED_SITES.search(host)):
                    before, reader.root = reader.root, host.removeprefix("www.")
                    await self._open(there)
                    if not self._queue and not found.boards:
                        reader.root = before
            elif exc.reason in ("script_only", "empty_page"):
                # The page shows nothing without its scripts, but its source may name the board.
                self._take(_Page(reader.address, "", "", [], 0, "", [], None, []))
            elif exc.reason != "not_found":
                if exc.reason in ("refused", "bot_check", "wait"):
                    self._shut.add(_host_of(url))
                guessed = url in self._guessed
                # A guessed site that leads nowhere says only that there is no such site.
                if not guessed or url.endswith("/careers") or exc.reason in _NOT_NOW - _DEAD:
                    self._miss(url, exc.reason, linked=not guessed)
            return
        self._take(page)

    def _miss(self, url: str, reason: str, *, linked: bool = True) -> None:
        self.found.unread[url] = reason
        if reason in _NOT_NOW or (linked and reason not in _ANSWERED):
            self._missed.append(reason)

    async def run(self) -> FoundBoards:
        found, reader = self.found, self._reader
        page = await reader.home()
        if page is None:
            found.home = reader.visit.reason or "connection_failed"
            self._shut |= {reader.root, f"www.{reader.root}"}
            page = reader.visit.pages[0] if reader.visit.pages else None
        if page:
            self._take(page)
        # Many sites build their menu by script, so the usual addresses are worth one try. A
        # careers site mostly stands on a server of its own.
        host = urlsplit(page.url).hostname if page else None
        guesses = [f"https://{host}/careers"] if host else []
        guesses += [f"https://{name}.{reader.root}/" for name in ("careers", "jobs")]
        while not found.boards and len(found.pages) < _PAGES:
            for url in [url for url in self._queue if _host_of(url) in self._shut]:
                self._queue.remove(url)
                self._miss(url, "after_refusal")
            if not self._queue:
                if found.others or not guesses:
                    break
                guess = guesses.pop(0)
                if guess.rstrip("/") in self._seen or (found.careers and "/careers" in guess[8:]):
                    continue
                self._queue = [guess]
                self._guessed.add(guess)
            await self._open(self._queue.pop(0))
        if found.boards:
            return found  # What was found makes every other page needless.
        if len(found.pages) >= _PAGES:
            found.unread |= dict.fromkeys(self._queue, "page_limit")
        # The home page is needless only when a careers page was read and the home page answered.
        answered = found.careers and (page or found.home in _ANSWERED)
        if found.home and not (found.others or answered):
            self._missed.insert(0, found.home)
        if self._missed:
            found.trouble = _REASONS[self._missed[0]]
            found.passing = any(reason in _NOT_NOW for reason in self._missed)
            found.barred = {*self._missed} & _NOT_NOW == {"network_blocked"}
        return found


async def find_boards(
    http: HttpGateway,
    domain: str,
    read_address: ReadAddress,
    refused: dict[str, tuple[float, str]],
) -> FoundBoards:
    return await _Search(http, domain, read_address, refused).run()


def board_row(board: Board) -> dict[str, JsonValue]:
    return {
        "board": board.board,
        "account": board.account,
        "address": board.address,
        "found_on": board.page,
    }
