"""Direct employer pages with published positions and same-site application links."""

from __future__ import annotations

import hashlib
import re
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlsplit

from pydantic import BaseModel, Field, JsonValue, ValidationError

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import JobPosting, Primitive
from pergamon.providers.base import SourceAdapter


class CareerSite(BaseModel, frozen=True, extra="forbid"):
    name: str
    host: str
    city: str
    street: str
    postal_code: str
    path: str = "/employment/"
    application_path: str | None = None
    office_path: str | None = None
    trade_name: bool = False

    @property
    def url(self) -> str:
        return f"https://{self.host}{self.path}"


SITES = {
    "my-guy-hvac": CareerSite(
        name="My Guy HVAC, Inc.",
        host="www.myguyhvac.com",
        city="Chicago",
        street="6134 N Milwaukee Ave",
        postal_code="60646",
    ),
    "ds-air-heating": CareerSite(
        name="D's Air & Heating, Inc.",
        host="dsairhvac.com",
        city="Chicago",
        street="549 N Monticello Ave",
        postal_code="60624",
        path="/careers",
        application_path="/contact",
    ),
    "mr-duct": CareerSite(
        name="Mr. Duct Heating & Air Conditioning",
        host="www.mrductcleaning.com",
        city="Chicago",
        street="2037 W Belle Plaine Ave",
        postal_code="60618",
        path="/contact/employment-opportunities",
        office_path="/service-areas",
        trade_name=True,
    ),
}


class CareerOptions(BaseModel, extra="forbid"):
    employer: Literal["my-guy-hvac", "ds-air-heating", "mr-duct"]


class _Breadcrumb(BaseModel):
    kind: Literal["BreadcrumbList"] = Field(alias="@type")
    name: str


class _BranchPage(HTMLParser):
    """Read published branch metadata and job headings, never application form inputs."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.names: set[str] = set()
        self.titles: list[str] = []
        self.visible: list[str] = []
        self._metadata: list[str] | None = None
        self._hidden = False
        self._depth = 0
        self._heading: list[str] | None = None
        self.feed(html)
        self.close()
        self.text = " ".join(" ".join(self.visible).split()).casefold()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attributes = dict(attrs)
        if tag in {"script", "style"}:
            self._hidden = True
            if attributes.get("type") == "application/ld+json":
                self._metadata = []
            return
        if tag == "div" and (self._depth or attributes.get("id") == "collapsibles"):
            self._depth += 1
        if tag == "h3" and self._depth == 1:
            self._heading = []

    def handle_data(self, data: str) -> None:
        if self._metadata is not None:
            self._metadata.append(data)
        if not self._hidden:
            self.visible.append(data)
            if self._heading is not None:
                self._heading.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in {"script", "style"}:
            self._hidden = False
            if self._metadata is not None:
                try:
                    markup = _Breadcrumb.model_validate_json("".join(self._metadata))
                except ValidationError:
                    # Other schema.org blocks cannot identify this employer.
                    self._metadata = None
                    return
                self.names.update(part.strip() for part in markup.name.split("|"))
                self._metadata = None
        if tag == "div" and self._depth:
            self._depth -= 1
        if tag == "h3" and self._heading is not None:
            self.titles.append(" ".join("".join(self._heading).split()))
            self._heading = None

    def openings(self, site: CareerSite, office: _BranchPage, office_url: str) -> list[JobPosting]:
        address = f"{site.street}. {site.city} IL {site.postal_code}"
        if site.name not in self.names & office.names or address.casefold() not in office.text:
            raise UpstreamError("Cannot confirm employer trading name and office on both pages")
        if (
            "current job openings" not in self.text
            or "application for employment" not in self.text
            or self._depth
            or not self.titles
            or not all(self.titles)
            or len(set(self.titles)) != len(self.titles)
            or re.search(
                r"\bno (?:current )?(?:job )?openings\b|\bnot (?:currently )?hiring\b", self.text
            )
        ):
            raise UpstreamError("Cannot verify distinct openings and the employer's application")
        return [
            JobPosting(
                provider="employer-pages",
                id="employer-pages:"
                + hashlib.sha256(f"{site.url}\n{title}".encode()).hexdigest()[:24],
                title=title,
                url=site.url,
                organization=site.name,
                identifiers={"employer_host": site.host},
                attributes={
                    "business_city": site.city,
                    "business_street": site.street,
                    "business_postal_code": site.postal_code,
                    "office_url": office_url,
                },
            )
            for title in self.titles
        ]


class _Applications(HTMLParser):
    """Only collect roles whose visible heading matches the linked application."""

    def __init__(self, site: CareerSite) -> None:
        super().__init__()
        self.site = site
        self.headings: set[str] = set()
        self.links: dict[str, str] = {}
        self.visible: list[str] = []
        self._heading: list[str] | None = None
        self._hidden = False
        self._article: str | None = None
        self._apply: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style"):
            self._hidden = True
        if self._hidden:
            return
        if self.site.application_path and tag == "article":
            if self._article is not None:
                raise UpstreamError("Unexpected nested job listing")
            self._article = ""
        if tag == "h3":
            self._heading = []
        if tag != "a":
            return
        link = urljoin(self.site.url, dict(attrs).get("href") or "")
        url = urlsplit(link)
        if url.scheme != "https" or url.netloc != self.site.host:
            return
        if self.site.application_path:
            if (
                self._article
                and url.path == self.site.application_path
                and not (url.query or url.fragment)
            ):
                self._apply = []
            return
        if url.path != "/employment/application/" or url.fragment:
            return
        params = parse_qs(url.query)
        if set(params) == {"p"} and len(params["p"]) == 1:
            self.links[params["p"][0]] = link

    def handle_data(self, data: str) -> None:
        if not self._hidden:
            self.visible.append(data)
            if self._heading is not None:
                self._heading.append(data)
            if self._apply is not None:
                self._apply.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style"):
            self._hidden = False
        if tag == "h3" and self._heading is not None:
            heading = " ".join("".join(self._heading).split())
            if self._article is not None:
                if self._article or not heading:
                    raise UpstreamError("Expected one job title per listing")
                self._article = heading
            self.headings.add(heading)
            self._heading = None
        if tag == "a" and self._apply is not None:
            if self._article and "".join(self._apply).strip().casefold() == "apply now":
                if self._article in self.links:
                    raise UpstreamError("Repeated job title without a unique application")
                self.links[self._article] = self.site.url
            self._apply = None
        if tag == "article" and self._article is not None:
            if self._article not in self.links:
                raise UpstreamError("An employer listing lacks a matching application link")
            self._article = None

    def openings(self) -> list[JobPosting]:
        page = " ".join(" ".join(self.visible).split()).casefold()
        site = self.site
        if not all(
            token.casefold() in page
            for token in (
                site.name,
                site.city,
                site.postal_code,
                site.street,
            )
        ):
            raise UpstreamError("The careers page no longer identifies the expected business")
        if re.search(
            r"(?:no (?:current |open )?(?:openings|positions)|not currently hiring)", page
        ):
            if self.links:
                raise UpstreamError("Position links conflict with the employer's vacancy notice")
            return []
        marker = "open positions" if site.application_path else "currently open positions"
        if self._article is not None or marker not in page or not self.links:
            raise UpstreamError("Cannot verify the employer's current listing format")
        if self.links.keys() - self.headings:
            raise UpstreamError("Position labels and application links disagree")
        return [
            JobPosting(
                provider="employer-pages",
                id="employer-pages:"
                + hashlib.sha256(
                    (f"{url}\n{title}" if site.application_path else url).encode()
                ).hexdigest()[:24],
                title=title,
                url=url,
                organization=site.name,
                identifiers={"employer_host": site.host},
                attributes={
                    "business_city": site.city,
                    "business_street": site.street,
                    "business_postal_code": site.postal_code,
                    **(
                        {"application_url": urljoin(site.url, site.application_path)}
                        if site.application_path
                        else {}
                    ),
                },
            )
            for title, url in self.links.items()
        ]


class CareerPages(SourceAdapter):
    provider_id = "employer-pages"

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Employer careers pages",
            description=(
                "First-party openings shown by registered employers with public application links."
            ),
            homepage=SITES["my-guy-hvac"].url,
            license="Employer website terms. Link to the original posting.",
            attribution="Employer careers page",
            capabilities=(
                CapabilityDescriptor(
                    id="jobs.list",
                    summary=(
                        "Read publicly listed job titles and original "
                        "application links by employer alias."
                    ),
                    input_model=CareerOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"jobs.list"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"employer": sorted(SITES)}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "jobs.list" or not isinstance(options, CareerOptions):
            raise UpstreamError("Unknown careers request")
        site = SITES[options.employer]
        response = await self.http.get(site.url, allowed_hosts=(site.host,))
        ensure_success(response, provider=self.provider_id)
        sources = [response.source_url()]
        if site.office_path:
            offices = await self.http.get(
                urljoin(site.url, site.office_path), allowed_hosts=(site.host,)
            )
            ensure_success(offices, provider=self.provider_id)
            sources.append(offices.source_url())
            jobs = _BranchPage(response.text).openings(
                site, _BranchPage(offices.text), offices.source_url()
            )
        else:
            parser = _Applications(site)
            parser.feed(response.text)
            parser.close()
            jobs = parser.openings()
        items: list[JsonValue] = [
            {"id": job.id, "title": job.title, "url": job.url} for job in jobs
        ]
        return AdapterResult(
            data={
                "employer": site.name,
                "jobs": items,
                "count": len(jobs),
                "limitations": (
                    "The employer lists these roles without dates. "
                    "Check the original page before applying."
                ),
            },
            primitives=list[Primitive](jobs),
            source_urls=sources,
            attribution=site.name,
        )
