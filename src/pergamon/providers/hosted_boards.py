"""Public job boards on Paylocity, ADP Workforce Now, Oracle Recruiting and UKG.

Hospitals, banks, builders and other firms outside software mostly use these. Each opens its board
without a login. The readers list ads and open one ad, and ``job_tools`` reads the text.
"""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from html import unescape

from bs4 import BeautifulSoup
from pydantic import JsonValue

from pergamon.contracts import AdapterResult, Page
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import parse_datetime
from pergamon.primitives import JobPosting
from pergamon.providers.utils import as_list, as_object

_GUID = r"[0-9A-Fa-f]{8}-(?:[0-9A-Fa-f]{4}-){3}[0-9A-Fa-f]{12}"
Jobs = tuple[list[JobPosting], AdapterResult]


def _text(value: object) -> str:
    return " ".join(str(value).split()) if isinstance(value, str | int) else ""


def _job(board: str, number: str, title: str, url: str, **fields: JsonValue) -> JobPosting:
    if not number or not title:
        raise UpstreamError(f"{board} sent an ad without a number or a title")
    attributes: dict[str, JsonValue] = {"id": number}
    for name in ("description", "department", "company"):
        if isinstance(value := fields.get(name), str) and value:
            attributes[name] = value
    place = _text(fields.get("place"))
    return JobPosting(
        id=f"{board}:{number}",
        provider=board,
        title=title,
        url=url,
        organization=_text(fields.get("company")) or None,
        locations=[place] if place else [],
        posted_at=parse_datetime(fields.get("posted")),
        attributes=attributes,
    )


def _reply(jobs: list[JobPosting], result: HttpResult, total: int | None = None) -> Jobs:
    return jobs, AdapterResult(
        data={}, source_urls=[result.url], page=Page(next_cursor=None, total=total)
    )


class HostedBoard(ABC):
    name: str
    account_form: str
    account: re.Pattern[str]
    page_size = 50
    # The board looks for words in ad texts, so the ads worth opening are known.
    searches = False
    # A list or a search holds the whole text of its ads, so none is opened.
    whole = False

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    def match(self, account: str) -> re.Match[str]:
        found = self.account.fullmatch(account)
        if found is None:
            raise InvalidOptions(f"{self.name} accounts look like {self.account_form}")
        return found

    @abstractmethod
    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs: ...

    @abstractmethod
    async def job(self, account: str, number: str) -> Jobs: ...


class PaylocityBoard(HostedBoard):
    name = "Paylocity"
    account_form = "the long code in recruiting.paylocity.com/recruiting/jobs/All/CODE"
    account = re.compile(_GUID)
    page_size = 100_000  # The page holds every ad.
    _host = "recruiting.paylocity.com"

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        self.match(account)
        page = await self._http.get(
            f"https://{self._host}/recruiting/jobs/All/{account}/jobs", allowed_hosts=(self._host,)
        )
        if page.status_code == 404 or "/JobNotFound" in page.url:
            raise ResourceNotFound(f"Paylocity has no job board {account}")
        ensure_success(page, provider="Paylocity")
        start = page.text.find("pageData = {")
        try:
            data = json.JSONDecoder().raw_decode(page.text, page.text.index("{", start))[0]
        except ValueError as exc:
            raise UpstreamError("The Paylocity board no longer holds its list of ads") from exc
        rows = as_list(as_object(data).get("Jobs") if start >= 0 else None, context="Paylocity ads")
        jobs = []
        for row in map(as_object, rows):
            place = as_object(row.get("JobLocation") or {})
            number = _text(row.get("JobId"))
            jobs.append(
                _job(
                    "paylocity",
                    number,
                    _text(row.get("JobTitle")),
                    f"https://{self._host}/Recruiting/Jobs/Details/{number}",
                    place=", ".join(filter(None, (_text(place.get(k)) for k in ("City", "State")))),
                    posted=row.get("PublishedDate"),
                    department=_text(row.get("HiringDepartment")),
                )
            )
        return _reply(jobs, page, len(jobs))

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._http.get(
            f"https://{self._host}/Recruiting/Jobs/Details/{number}", allowed_hosts=(self._host,)
        )
        if page.status_code == 404 or "/JobNotFound" in page.url:
            raise ResourceNotFound(f"Paylocity ad not found: {number}")
        ensure_success(page, provider="Paylocity")
        script = BeautifulSoup(page.text, "html.parser").find("script", type="application/ld+json")
        try:
            ad = as_object(json.loads(script.get_text(), strict=False) if script else None)
        except ValueError as exc:
            raise UpstreamError("A Paylocity ad could not be read") from exc
        company = as_object(ad.get("hiringOrganization") or {})
        job = _job(
            "paylocity",
            number,
            unescape(_text(ad.get("title"))),
            page.url,
            company=unescape(_text(company.get("name"))),
            description=ad.get("description"),
            posted=ad.get("datePosted"),
        )
        return _reply([job], page)


class AdpBoard(HostedBoard):
    name = "ADP Workforce Now"
    account_form = "the cid code of the workforcenow.adp.com address, or cid:ccId"
    account = re.compile(rf"({_GUID})(?::(\w+))?")
    _host = "workforcenow.adp.com"
    _root = (
        f"https://{_host}/mascsr/default/careercenter/public/events/staffing/v1/job-requisitions"
    )

    async def _get(
        self, account: str, path: str = "", more: dict[str, str | int] | None = None
    ) -> HttpResult:
        found = self.match(account)
        page = await self._http.get(
            self._root + path,
            allowed_hosts=(self._host,),
            params={"cid": found[1], "ccId": found[2] or "", "lang": "en_US", **(more or {})},
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"ADP has no {'ad' if path else 'job board'} {path or account}")
        ensure_success(page, provider="ADP")
        return page

    def _one(self, account: str, row: dict[str, JsonValue]) -> JobPosting:
        found = self.match(account)
        places = [as_object(each) for each in as_list(row.get("requisitionLocations") or [])]
        named = [_text(as_object(each.get("nameCode") or {}).get("shortName")) for each in places]
        address = (
            f"https://{self._host}/mascsr/default/mdf/recruitment/recruitment.html?cid={found[1]}"
            + (f"&ccId={found[2]}" if found[2] else "")
        )
        return _job(
            "adp",
            _text(row.get("itemID")),
            _text(row.get("requisitionTitle")),
            address,
            description=row.get("requisitionDescription"),
            place="; ".join(filter(None, named)),
            posted=row.get("postDate"),
        )

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        page = await self._get(account, more={"$top": self.page_size, "$skip": offset})
        reply = as_object(page.json(), context="ADP ads")
        total = as_object(reply.get("meta"), context="ADP count").get("totalNumber")
        rows = as_list(reply.get("jobRequisitions"), context="ADP ads")
        jobs = [self._one(account, as_object(row)) for row in rows]
        return _reply(jobs, page, total if isinstance(total, int) else None)

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._get(account, f"/{number}")
        return _reply([self._one(account, as_object(page.json(), context="ADP ad"))], page)


class OracleBoard(HostedBoard):
    name = "Oracle Recruiting"
    account_form = "abcd.fa.us2/CX_1, from abcd.fa.us2.oraclecloud.com/hcmUI/.../sites/CX_1"
    account = re.compile(r"([a-z0-9-]+\.fa(?:\.[a-z0-9-]+){1,2})/([\w-]+)", re.I)
    page_size = 100
    searches = True

    def _place(self, account: str) -> tuple[str, str]:
        found = self.match(account)
        return f"{found[1].lower()}.oraclecloud.com", found[2]

    async def _get(self, account: str, resource: str, **params: str) -> HttpResult:
        host, _ = self._place(account)
        page = await self._http.get(
            f"https://{host}/hcmRestApi/resources/latest/{resource}",
            allowed_hosts=("*.oraclecloud.com",),
            params={"onlyData": "true", **params},
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"Oracle has no job board {account}")
        ensure_success(page, provider="Oracle Recruiting")
        return page

    def _one(self, account: str, row: dict[str, JsonValue]) -> JobPosting:
        host, site = self._place(account)
        number = _text(row.get("Id"))
        texts = [
            row.get(f"External{name}Str")
            for name in ("Description", "Responsibilities", "Qualifications")
        ]
        return _job(
            "oracle",
            number,
            _text(row.get("Title")),
            f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{number}",
            description="\n".join(text for text in texts if isinstance(text, str)),
            place=row.get("PrimaryLocation"),
            posted=row.get("PostedDate") or row.get("ExternalPostedStartDate"),
            department=_text(row.get("Category")),
        )

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        site = self._place(account)[1]
        finder = f"findReqs;siteNumber={site},limit={self.page_size},offset={offset}"
        # Commas and semicolons part the terms of this address.
        plain = re.sub(r'[,;="]+', " ", words).strip()
        finder += f',keyword="{plain}"' if plain else ",sortBy=POSTING_DATES_DESC"
        page = await self._get(
            account, "recruitingCEJobRequisitions", expand="requisitionList", finder=finder
        )
        items = as_list(as_object(page.json(), context="Oracle ads").get("items"))
        found = as_object(items[0] if items else None, context="Oracle ads")
        total = found.get("TotalJobsCount")
        jobs = [
            self._one(account, as_object(row))
            for row in as_list(found.get("requisitionList"), context="Oracle ads")
        ]
        return _reply(jobs, page, total if isinstance(total, int) else None)

    async def job(self, account: str, number: str) -> Jobs:
        site = self._place(account)[1]
        page = await self._get(
            account,
            "recruitingCEJobRequisitionDetails",
            expand="all",
            finder=f'ById;Id="{number}",siteNumber={site}',
        )
        items = as_list(as_object(page.json(), context="Oracle ad").get("items"))
        if not items:
            raise ResourceNotFound(f"Oracle ad not found: {number}")
        return _reply([self._one(account, as_object(items[0]))], page)


class UkgBoard(HostedBoard):
    name = "UKG"
    account_form = "recruiting2.ultipro.com/ABC1000ABCD/CODE, from its /JobBoard/CODE address"
    account = re.compile(
        rf"(recruiting\d*\.ultipro\.(?:com|ca)|recruiting\.ukg\.net)/(\w+)/({_GUID})", re.I
    )
    _hosts = ("*.ultipro.com", "*.ultipro.ca", "recruiting.ukg.net")

    def _root(self, account: str) -> str:
        found = self.match(account)
        return f"https://{found[1].lower()}/{found[2]}/JobBoard/{found[3]}"

    def _one(self, account: str, row: dict[str, JsonValue]) -> JobPosting:
        number = _text(row.get("Id"))
        places = []
        for each in map(as_object, as_list(row.get("Locations") or [])):
            address = as_object(each.get("Address") or {})
            state = as_object(address.get("State") or {}).get("Code")
            places.append(", ".join(filter(None, (_text(address.get("City")), _text(state)))))
        return _job(
            "ukg",
            number,
            _text(row.get("Title")),
            f"{self._root(account)}/OpportunityDetail?opportunityId={number}",
            description=row.get("Description"),
            place="; ".join(filter(None, places)),
            posted=row.get("PostedDate"),
            department=_text(row.get("JobCategoryName")),
        )

    async def jobs(self, account: str, *, words: str = "", offset: int = 0) -> Jobs:
        page = await self._http.post_json(
            f"{self._root(account)}/JobBoardView/LoadSearchResults",
            allowed_hosts=self._hosts,
            json_body={
                "opportunitySearch": {
                    "Top": self.page_size,
                    "Skip": offset,
                    "QueryString": words,
                    "OrderBy": [
                        {
                            "Value": "postedDateDesc",
                            "PropertyName": "PostedDate",
                            "Ascending": False,
                        }
                    ],
                    "Filters": [],
                }
            },
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"UKG has no job board {account}")
        ensure_success(page, provider="UKG")
        reply = as_object(page.json(), context="UKG ads")
        total = reply.get("totalCount")
        rows = as_list(reply.get("opportunities"), context="UKG ads")
        jobs = [self._one(account, as_object(row)) for row in rows]
        return _reply(jobs, page, total if isinstance(total, int) else None)

    async def job(self, account: str, number: str) -> Jobs:
        page = await self._http.get(
            f"{self._root(account)}/OpportunityDetail",
            allowed_hosts=self._hosts,
            params={"opportunityId": number},
        )
        if page.status_code == 404:
            raise ResourceNotFound(f"UKG ad not found: {number}")
        ensure_success(page, provider="UKG")
        mark = "CandidateOpportunityDetail("
        start = page.text.find(mark)
        try:
            ad = json.JSONDecoder().raw_decode(page.text, start + len(mark))[0]
        except ValueError as exc:
            raise UpstreamError("A UKG ad could not be read") from exc
        if start < 0:
            raise UpstreamError("A UKG ad could not be read")
        return _reply([self._one(account, as_object(ad, context="UKG ad"))], page)


HOSTED: dict[str, type[HostedBoard]] = {
    "paylocity": PaylocityBoard,
    "adp": AdpBoard,
    "oracle": OracleBoard,
    "ukg": UkgBoard,
}


def hosted_address(
    host: str, path: list[str], query: dict[str, list[str]]
) -> tuple[str, str] | None:
    """The board and account in an address of one of these systems, or nothing."""
    if host == "recruiting.paylocity.com":
        code = next((part for part in path if re.fullmatch(_GUID, part)), None)
        return ("paylocity", code.lower()) if code else None
    if host == "workforcenow.adp.com":
        cid = next(iter(query.get("cid", [])), "")
        center = next(iter(query.get("ccId", [])), "")
        if not re.fullmatch(_GUID, cid):
            return None
        return "adp", cid + (f":{center}" if re.fullmatch(r"\w+", center) else "")
    if "JobBoard" in path[1:-1]:
        account = f"{host}/{path[0]}/{path[path.index('JobBoard') + 1]}"
        return ("ukg", account) if UkgBoard.account.fullmatch(account) else None
    if host.endswith(".oraclecloud.com") and "sites" in path[:-1]:
        account = f"{host.removesuffix('.oraclecloud.com')}/{path[path.index('sites') + 1]}"
        return ("oracle", account) if OracleBoard.account.fullmatch(account) else None
    return None
