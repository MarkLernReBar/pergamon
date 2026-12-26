"""The public job board of a company, found from its own website.

A careers page links to the board or loads it in a frame or script. The visit starts at the home
page, follows the careers link and stops at the first board. It is made by the reader of
``company_sites``, which waits between pages, keeps to one site and stops at a refusal.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from pydantic import JsonValue

from pergamon.errors import InvalidOptions
from pergamon.http import HttpGateway
from pergamon.providers.company_sites import (
    _DOMAIN,
    _REASONS,
    _SHARED_SITES,
    _host_of,
    _Link,
    _Page,
    _Reader,
    _same_site,
    _Unread,
)

_PAGES = 6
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
    (r"(?:^|\.)applytojob\.com$", "JazzHR"),
    (r"(?:^|\.)jobvite\.com$", "Jobvite"),
    (r"(?:^|\.)paycomonline\.net$", "Paycom"),
    (r"(?:^|\.)(?:workforcenow|recruiting|myjobs|recruiting2?)\.adp\.com$", "ADP"),
    (r"(?:^|\.)(?:taleo\.net)$", "Oracle Taleo"),
    (r"\.oraclecloud\.com$", "Oracle Recruiting"),
    (r"(?:^|\.)(?:successfactors\.(?:com|eu)|jobs2web\.com|sapsf\.(?:com|eu))$", "SuccessFactors"),
    (r"(?:^|\.)dayforcehcm\.com$", "Dayforce"),
    (r"(?:^|\.)paycor(?:ats)?\.com$|(?:^|\.)newton\.newtonsoftware\.com$", "Paycor"),
    (r"(?:^|\.)eightfold\.ai$", "Eightfold"),
    (r"(?:^|\.)avature\.net$", "Avature"),
    (r"(?:^|\.)teamtailor\.com$", "Teamtailor"),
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
    (r"(?:^|\.)careerplug\.com$", "CareerPlug"),
    (r"(?:^|\.)jobs\.polymer\.co$", "Polymer"),
    (r"(?:^|\.)welcometothejungle\.com$", "Welcome to the Jungle"),
    (r"(?:^|\.)workatastartup\.com$", "Work at a Startup"),
)
_OTHERS = tuple((re.compile(pattern), name) for pattern, name in _OTHER_SYSTEMS)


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
    trouble: str | None = None

    def note(self) -> str:
        if self.boards:
            return f"The board was found on {self.boards[0].page}."
        if self.others:
            named = ", ".join(f"{name} at {link}" for name, link in self.others.items())
            return f"The company takes applications on {named}, which no reader covers."
        return self.note_on_site()

    def note_on_site(self) -> str:
        if self.trouble and not self.pages:
            return f"The website {self.domain} could not be read, because {self.trouble}."
        if self.careers:
            return (
                f"The careers page {self.careers} names no known job board. The company may list "
                "its jobs on its own page or load them by script."
            )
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
                if pattern.search(host):
                    found.others.setdefault(name, link.url[:300])
            continue
        if (board, account.casefold()) not in {
            (b.board, b.account.casefold()) for b in found.boards
        }:
            found.boards.append(Board(board, account, link.url[:300], page.url))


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


async def find_boards(
    http: HttpGateway,
    domain: str,
    read_address: ReadAddress,
    refused: dict[str, tuple[float, str]],
) -> FoundBoards:
    found = FoundBoards(domain)
    reader = _Reader(http, domain, False, refused)
    page = await reader.home()
    if page is None:
        reason = reader.visit.reason or "connection_failed"
        found.trouble = _REASONS.get(reason, reason)
        if not reader.visit.pages:
            return found
        page = reader.visit.pages[0]
    seen = {page.url.rstrip("/")}
    found.pages.append(page.url)
    _boards_on(page, read_address, found)
    queue = _next_pages(page, reader.root, seen)
    # Many sites build their menu by script, so the usual address is worth one try.
    guess = f"https://{urlsplit(page.url).hostname}/careers"
    while not found.boards and len(found.pages) < _PAGES:
        if not queue:
            if guess in seen or found.careers or found.others:
                break
            queue = [guess]
        url = queue.pop(0)
        seen.add(url.rstrip("/"))
        try:
            page = await reader.open(url)
        except _Unread as exc:
            if exc.reason == "moved":
                # The careers address of the company may lead straight to its board.
                target = _Page(url, "", "", [], 0, "", [], None, [])
                target.links.append(_Link("link_redirect", exc.address, ""))
                _boards_on(target, read_address, found)
            elif exc.reason in ("refused", "bot_check", "wait"):
                found.trouble = _REASONS[exc.reason]
                break
            continue
        found.pages.append(page.url)
        seen.add(page.url.rstrip("/"))
        found.careers = found.careers or page.url
        _boards_on(page, read_address, found)
        deeper = _next_pages(page, reader.root, seen)
        queue = [*deeper, *(url for url in queue if url not in deeper)]
    return found


def board_row(board: Board) -> dict[str, JsonValue]:
    return {
        "board": board.board,
        "account": board.account,
        "address": board.address,
        "found_on": board.page,
    }
