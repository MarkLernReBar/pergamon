from __future__ import annotations

from typing import cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int


class BreezyJobsOptions(BaseModel):
    company: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)


class PinpointJobsOptions(BaseModel):
    tenant: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)


class PinpointJobOptions(PinpointJobsOptions):
    id: str = Field(pattern=r"^[0-9]+$", max_length=40)


class BambooHRJobsOptions(BaseModel):
    company: str = Field(pattern=r"^[a-z0-9-]+$", max_length=120)


class BambooHRJobOptions(BambooHRJobsOptions):
    id: str = Field(pattern=r"^[0-9]+$", max_length=40)


class BreezyAdapter(SourceAdapter):
    provider_id = "breezy"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Breezy HR job boards",
            description="Read public Breezy HR job boards.",
            homepage="https://breezy.hr",
            license="Public job-board data; employer content terms apply",
            attribution="Breezy HR / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary="List jobs on a Breezy HR board.",
                    input_model=BreezyJobsOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "jobs.list":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        board = cast(BreezyJobsOptions, options)
        result = await self._http.get(
            f"https://{board.company}.breezy.hr/json",
            allowed_hosts=("*.breezy.hr",),
        )
        ensure_success(result, provider=self.provider_id)
        jobs = as_list(result.json(), context="Breezy jobs")
        return AdapterResult(
            data={"company": board.company, "jobs": jobs, "count": len(jobs)},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=len(jobs)),
            attribution="Breezy HR / hiring employer",
        )


class PinpointAdapter(SourceAdapter):
    provider_id = "pinpoint"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Pinpoint job boards",
            description="Read public Pinpoint careers sites.",
            homepage="https://www.pinpointhq.com",
            license="Public job-board data; employer content terms apply",
            attribution="Pinpoint / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary="List jobs on a Pinpoint careers site.",
                    input_model=PinpointJobsOptions,
                ),
                CapabilityDescriptor(
                    id="jobs.get",
                    summary="Get one Pinpoint job by id.",
                    input_model=PinpointJobOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "jobs.list":
            return await self._list(cast(PinpointJobsOptions, options))
        if capability_id == "jobs.get":
            return await self._get(cast(PinpointJobOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _fetch(self, tenant: str) -> tuple[list[JsonValue], str]:
        result = await self._http.get(
            f"https://{tenant}.pinpointhq.com/postings.json",
            allowed_hosts=("*.pinpointhq.com",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"Pinpoint board not found: {tenant}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Pinpoint board")
        return as_list(payload.get("data"), context="Pinpoint jobs"), result.url

    async def _list(self, options: PinpointJobsOptions) -> AdapterResult:
        jobs, url = await self._fetch(options.tenant)
        return AdapterResult(
            data={"tenant": options.tenant, "jobs": jobs, "count": len(jobs)},
            source_urls=[url],
            page=Page(next_cursor=None, total=len(jobs)),
            attribution="Pinpoint / hiring employer",
        )

    async def _get(self, options: PinpointJobOptions) -> AdapterResult:
        jobs, url = await self._fetch(options.tenant)
        for job in jobs:
            if isinstance(job, dict) and str(job.get("id")) == options.id:
                return AdapterResult(
                    data={"job": job},
                    source_urls=[url],
                    attribution="Pinpoint / hiring employer",
                )
        if jobs and not any(isinstance(job, dict) and job.get("id") for job in jobs):
            raise UpstreamError("Pinpoint sent jobs without an id, so none could be checked")
        raise ResourceNotFound(f"Pinpoint job not found: {options.id}")


class BambooHRAdapter(SourceAdapter):
    provider_id = "bamboohr"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="BambooHR job boards",
            description="Read public BambooHR career boards and job details.",
            homepage="https://www.bamboohr.com",
            license="Public job-board data; employer content terms apply",
            attribution="BambooHR / hiring employer",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary="List jobs on a BambooHR board.",
                    input_model=BambooHRJobsOptions,
                ),
                CapabilityDescriptor(
                    id="jobs.get",
                    summary="Get one BambooHR job by id.",
                    input_model=BambooHRJobOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "jobs.list":
            return await self._list(cast(BambooHRJobsOptions, options))
        if capability_id == "jobs.get":
            return await self._get(cast(BambooHRJobOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _list(self, options: BambooHRJobsOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://{options.company}.bamboohr.com/careers/list",
            allowed_hosts=("*.bamboohr.com",),
        )
        # A company without a board is sent on to BambooHR's own site.
        if result.status_code == 404 or (
            urlsplit(result.url).hostname != f"{options.company}.bamboohr.com".lower()
        ):
            raise ResourceNotFound(f"BambooHR board not found: {options.company}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="BambooHR jobs")
        jobs = as_list(payload.get("result"), context="BambooHR job list")
        meta = as_object(payload.get("meta"), context="BambooHR metadata")
        total = optional_int(meta.get("totalCount"))
        return AdapterResult(
            data={"company": options.company, "jobs": jobs, "count": len(jobs), "total": total},
            source_urls=[result.url],
            page=Page(next_cursor=None, total=total),
            attribution="BambooHR / hiring employer",
        )

    async def _get(self, options: BambooHRJobOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://{options.company}.bamboohr.com/careers/{options.id}/detail",
            allowed_hosts=("*.bamboohr.com",),
        )
        if result.status_code == 404:
            raise ResourceNotFound(f"BambooHR job not found: {options.id}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="BambooHR job")
        job = as_object(payload.get("result"), context="BambooHR job result")
        return AdapterResult(
            data={"job": as_object(job.get("jobOpening"), context="BambooHR job opening")},
            source_urls=[result.url],
            attribution="BambooHR / hiring employer",
        )
