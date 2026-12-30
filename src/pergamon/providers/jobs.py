from __future__ import annotations

from typing import cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, identified, optional_int

GREENHOUSE_HOSTS = ("boards-api.greenhouse.io",)
LEVER_HOSTS = ("api.lever.co",)
ASHBY_HOSTS = ("api.ashbyhq.com",)
SMARTRECRUITERS_HOSTS = ("api.smartrecruiters.com",)
WORKABLE_HOSTS = ("apply.workable.com",)
WORKDAY_HOSTS = ("*.myworkdayjobs.com", "*.myworkdaysite.com")


class GreenhouseJobsOptions(BaseModel):
    board_token: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    include_content: bool = False


class GreenhouseJobOptions(GreenhouseJobsOptions):
    job_id: int = Field(ge=1)


class LeverPostingsOptions(BaseModel):
    site: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=120)
    limit: int = Field(default=50, ge=1, le=100)
    skip: int = Field(default=0, ge=0, le=10_000)
    team: str | None = Field(default=None, max_length=120)


class LeverPostingOptions(BaseModel):
    site: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=120)
    posting_id: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=120)


class AshbyBoardOptions(BaseModel):
    # Some names are a domain or two words, such as example.ai or Acme Labs.
    board_name: str = Field(pattern=r"^[A-Za-z0-9_-][A-Za-z0-9._ -]*$", max_length=120)


class SmartRecruitersPostingsOptions(BaseModel):
    company: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=120)
    query: str | None = Field(default=None, max_length=300)
    limit: int = Field(default=50, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class SmartRecruitersPostingOptions(BaseModel):
    company: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=120)
    posting_id: str = Field(pattern=r"^[A-Za-z0-9-]+$", max_length=120)


class WorkableJobsOptions(BaseModel):
    account: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)


class WorkableJobOptions(WorkableJobsOptions):
    shortcode: str = Field(pattern=r"^[A-Z0-9]+$", max_length=40)


class WorkdaySearchOptions(BaseModel):
    tenant: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    wd: int = Field(ge=1, le=999)
    site: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=160)
    search_text: str = Field(default="", max_length=300)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class WorkdayJobOptions(BaseModel):
    tenant: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)
    wd: int = Field(ge=1, le=999)
    site: str = Field(pattern=r"^[A-Za-z0-9_-]+$", max_length=160)
    path: str = Field(min_length=5, max_length=500)


class GreenhouseAdapter(SourceAdapter):
    provider_id = "greenhouse"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Greenhouse job boards",
            description="Read public Greenhouse job boards, postings, departments, and offices.",
            homepage="https://www.greenhouse.com",
            license="Public job-board data; employer content terms apply",
            attribution="Greenhouse / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary="List all jobs on a Greenhouse board.",
                    input_model=GreenhouseJobsOptions,
                ),
                CapabilityDescriptor(
                    id="jobs.get",
                    summary="Get one Greenhouse job by board token and job id.",
                    input_model=GreenhouseJobOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "jobs.list":
            jobs = cast(GreenhouseJobsOptions, options)
            return await self._list(jobs)
        if capability_id == "jobs.get":
            job = cast(GreenhouseJobOptions, options)
            return await self._get(job)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _list(self, options: GreenhouseJobsOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://boards-api.greenhouse.io/v1/boards/{options.board_token}/jobs",
            allowed_hosts=GREENHOUSE_HOSTS,
            params={"content": "true" if options.include_content else "false"},
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Greenhouse jobs")
        jobs = as_list(payload.get("jobs"), context="Greenhouse jobs list")
        return AdapterResult(
            data={"board": options.board_token, "jobs": jobs, "count": len(jobs)},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(jobs)),
            attribution="Greenhouse / hiring employer",
        )

    async def _get(self, options: GreenhouseJobOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://boards-api.greenhouse.io/v1/boards/{options.board_token}"
            f"/jobs/{options.job_id}",
            allowed_hosts=GREENHOUSE_HOSTS,
            params={"content": "true" if options.include_content else "false"},
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Greenhouse job not found: {options.job_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="Greenhouse job")
        return AdapterResult(
            data={"job": identified(record, "id", context="Greenhouse job")},
            source_urls=[result.url],
            attribution="Greenhouse / hiring employer",
        )


class LeverAdapter(SourceAdapter):
    provider_id = "lever"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Lever job boards",
            description="Read public Lever postings for an employer site.",
            homepage="https://www.lever.co",
            license="Public job-board data; employer content terms apply",
            attribution="Lever / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="postings.list",
                    summary="List and filter public Lever postings.",
                    input_model=LeverPostingsOptions,
                ),
                CapabilityDescriptor(
                    id="postings.get",
                    summary="Get one Lever posting by id.",
                    input_model=LeverPostingOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "postings.list":
            return await self._list(cast(LeverPostingsOptions, options))
        if capability_id == "postings.get":
            return await self._get(cast(LeverPostingOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _list(self, options: LeverPostingsOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "mode": "json",
            "limit": options.limit,
            "skip": options.skip,
        }
        if options.team:
            params["team"] = options.team
        result = await self._http.get(
            f"https://api.lever.co/v0/postings/{options.site}",
            allowed_hosts=LEVER_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        postings = as_list(result.json(), context="Lever postings")
        next_cursor = str(options.skip + options.limit) if len(postings) == options.limit else None
        return AdapterResult(
            data={"site": options.site, "postings": postings, "count": len(postings)},
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=None),
            attribution="Lever / hiring employer",
        )

    async def _get(self, options: LeverPostingOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.lever.co/v0/postings/{options.site}/{options.posting_id}",
            allowed_hosts=LEVER_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Lever posting not found: {options.posting_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="Lever posting")
        return AdapterResult(
            data={"posting": identified(record, "id", context="Lever posting")},
            source_urls=[result.url],
            attribution="Lever / hiring employer",
        )


class AshbyAdapter(SourceAdapter):
    provider_id = "ashby"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Ashby job boards",
            description="Read public Ashby job boards and structured compensation.",
            homepage="https://www.ashbyhq.com",
            license="Public job-board data; employer content terms apply",
            attribution="Ashby / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="board.get",
                    summary="Get all public jobs for an Ashby board.",
                    input_model=AshbyBoardOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "board.get":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        board = cast(AshbyBoardOptions, options)
        result = await self._http.get(
            f"https://api.ashbyhq.com/posting-api/job-board/{quote(board.board_name)}",
            allowed_hosts=ASHBY_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Ashby board not found: {board.board_name}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Ashby board")
        jobs = as_list(payload.get("jobs"), context="Ashby jobs")
        return AdapterResult(
            data={"board": board.board_name, "jobs": jobs, "count": len(jobs)},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(jobs)),
            attribution="Ashby / hiring employer",
        )


class SmartRecruitersAdapter(SourceAdapter):
    provider_id = "smartrecruiters"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SmartRecruiters",
            description="Read public SmartRecruiters postings for an employer.",
            homepage="https://www.smartrecruiters.com",
            license="Public job-board data; employer content terms apply",
            attribution="SmartRecruiters / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="postings.list",
                    summary="List public SmartRecruiters postings.",
                    input_model=SmartRecruitersPostingsOptions,
                ),
                CapabilityDescriptor(
                    id="postings.get",
                    summary="Get one SmartRecruiters posting.",
                    input_model=SmartRecruitersPostingOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "postings.list":
            return await self._list(cast(SmartRecruitersPostingsOptions, options))
        if capability_id == "postings.get":
            return await self._get(cast(SmartRecruitersPostingOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _list(self, options: SmartRecruitersPostingsOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "limit": options.limit,
            "offset": options.offset,
        }
        if options.query:
            params["q"] = options.query
        result = await self._http.get(
            f"https://api.smartrecruiters.com/v1/companies/{options.company}/postings",
            allowed_hosts=SMARTRECRUITERS_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="SmartRecruiters postings")
        postings = as_list(payload.get("content"), context="SmartRecruiters content")
        total = optional_int(payload.get("totalFound"))
        if not postings and total is not None and total > options.offset:
            raise UpstreamError(f"SmartRecruiters counts {total} postings but sent none of them")
        next_cursor = None
        if total is not None and options.offset + len(postings) < total:
            next_cursor = str(options.offset + options.limit)
        return AdapterResult(
            data={
                "company": options.company,
                "postings": postings,
                "count": len(postings),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="SmartRecruiters / hiring employer",
        )

    async def _get(self, options: SmartRecruitersPostingOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://api.smartrecruiters.com/v1/companies/{options.company}"
            f"/postings/{options.posting_id}",
            allowed_hosts=SMARTRECRUITERS_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"SmartRecruiters posting not found: {options.posting_id}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="SmartRecruiters posting")
        return AdapterResult(
            data={"posting": identified(record, "id", context="SmartRecruiters posting")},
            source_urls=[result.url],
            attribution="SmartRecruiters / hiring employer",
        )


class WorkableAdapter(SourceAdapter):
    provider_id = "workable"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Workable job boards",
            description="Read public Workable job boards and posting details.",
            homepage="https://www.workable.com",
            license="Public job-board data; employer content terms apply",
            attribution="Workable / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary="List jobs on a Workable account.",
                    input_model=WorkableJobsOptions,
                ),
                CapabilityDescriptor(
                    id="jobs.get",
                    summary="Get one Workable job by shortcode.",
                    input_model=WorkableJobOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "jobs.list":
            return await self._list(cast(WorkableJobsOptions, options))
        if capability_id == "jobs.get":
            return await self._get(cast(WorkableJobOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _fetch(self, account: str) -> tuple[dict[str, JsonValue], str]:
        result = await self._http.get(
            f"https://apply.workable.com/api/v1/widget/accounts/{account}?details=true",
            allowed_hosts=WORKABLE_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Workable account not found: {account}")
        ensure_success(result, provider=self.provider_id)
        return as_object(result.json(), context="Workable board"), result.url

    async def _list(self, options: WorkableJobsOptions) -> AdapterResult:
        payload, url = await self._fetch(options.account)
        jobs = as_list(payload.get("jobs"), context="Workable jobs")
        return AdapterResult(
            data={"account": options.account, "jobs": jobs, "count": len(jobs)},
            source_urls=[url],
            page=Page(next_cursor=None, total=len(jobs)),
            attribution="Workable / hiring employer",
        )

    async def _get(self, options: WorkableJobOptions) -> AdapterResult:
        payload, url = await self._fetch(options.account)
        jobs = as_list(payload.get("jobs"), context="Workable jobs")
        for job in jobs:
            if isinstance(job, dict) and job.get("shortcode") == options.shortcode:
                return AdapterResult(
                    data={"job": job},
                    source_urls=[url],
                    attribution="Workable / hiring employer",
                )
        if jobs and not any(isinstance(job, dict) and job.get("shortcode") for job in jobs):
            raise UpstreamError("Workable sent jobs without a shortcode, so none could be checked")
        raise ResourceNotFound(f"Workable job not found: {options.shortcode}")


class WorkdayAdapter(SourceAdapter):
    provider_id = "workday"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Workday career sites",
            description="Search public Workday Recruiting career sites by tenant and site.",
            homepage="https://www.workday.com",
            license="Public job-board data; employer content terms apply",
            attribution="Workday / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.search",
                    summary="Search a Workday career site.",
                    input_model=WorkdaySearchOptions,
                ),
                CapabilityDescriptor(
                    id="jobs.get",
                    summary="Get one Workday job by its public job path.",
                    input_model=WorkdayJobOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "jobs.search":
            return await self._search(cast(WorkdaySearchOptions, options))
        if capability_id == "jobs.get":
            return await self._get(cast(WorkdayJobOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    @staticmethod
    def _base(tenant: str, wd: int, site: str) -> str:
        return f"https://{tenant}.wd{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}"

    async def _search(self, options: WorkdaySearchOptions) -> AdapterResult:
        body: dict[str, JsonValue] = {
            "appliedFacets": {},
            "limit": options.limit,
            "offset": options.offset,
            "searchText": options.search_text,
        }
        result = await self._http.post_json(
            f"{self._base(options.tenant, options.wd, options.site)}/jobs",
            allowed_hosts=WORKDAY_HOSTS,
            json_body=body,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Workday jobs")
        postings = as_list(payload.get("jobPostings"), context="Workday job postings")
        total = optional_int(payload.get("total"))
        if not postings and total is not None and total > options.offset:
            raise UpstreamError(f"Workday counts {total} postings but sent none of them")
        next_cursor = None
        if total is not None and options.offset + len(postings) < total:
            next_cursor = str(options.offset + options.limit)
        return AdapterResult(
            data={
                "tenant": options.tenant,
                "site": options.site,
                "jobs": postings,
                "count": len(postings),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="Workday / hiring employer",
        )

    async def _get(self, options: WorkdayJobOptions) -> AdapterResult:
        if not options.path.startswith("/job/") or ".." in options.path:
            raise InvalidOptions("Workday job path must start with /job/ and contain no '..'")
        path = quote(options.path, safe="/")
        result = await self._http.get(
            f"{self._base(options.tenant, options.wd, options.site)}{path}",
            allowed_hosts=WORKDAY_HOSTS,
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Workday job not found: {options.path}")
        ensure_success(result, provider=self.provider_id)
        record = as_object(result.json(), context="Workday job")
        return AdapterResult(
            data={"job": identified(record, "jobPostingInfo", context="Workday job")},
            source_urls=[result.url],
            attribution="Workday / hiring employer",
        )
