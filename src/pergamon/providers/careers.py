"""Direct employer pages with published positions and same-site application links."""

from __future__ import annotations

import hashlib
import json
import re
from html.parser import HTMLParser
from typing import Literal
from urllib.parse import parse_qs, urljoin, urlsplit

from pydantic import BaseModel, Field, JsonValue, ValidationError, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Document, JobPosting, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import ensure_readable_html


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


class NoticeSite(CareerSite):
    trading_name: str
    office_path: str


NOTICES = {
    "ralphs-heating": NoticeSite(
        name="Ralph's Heating Service, Inc.",
        trading_name="Ralph's Heating & Air Conditioning",
        host="www.ralphsheating.net",
        path="/about/employment.php",
        office_path="/contact.php",
        city="Chicago",
        street="2714 East 79th Street",
        postal_code="60649",
    ),
}


class NoticeOptions(BaseModel, extra="forbid"):
    site: Literal["ralphs-heating"]


class CareerOptions(BaseModel, extra="forbid"):
    employer: Literal["my-guy-hvac", "ds-air-heating", "mr-duct"]


class CareerUrlOptions(BaseModel, extra="forbid"):
    url: str = Field(description="Any public HTTP or HTTPS employer careers page URL.")

    @field_validator("url")
    @classmethod
    def check_url(cls, value: str) -> str:
        parsed = urlsplit(value.strip())
        host = (parsed.hostname or "").rstrip(".").lower()
        if parsed.scheme not in {"http", "https"}:
            raise ValueError("Only HTTP and HTTPS careers URLs are allowed.")
        if parsed.username or parsed.password:
            raise ValueError("Credentials in careers URLs are not allowed.")
        if not host or "." not in host or host.endswith((".local", ".internal", ".localhost")):
            raise ValueError("Supply a public employer careers page URL.")
        return value.strip()


class _GenericCareersParser(HTMLParser):
    """Extract schema.org JobPosting blocks or visible job links/headings from any careers page."""

    _JOB_HREF = re.compile(
        r"/(?:jobs?|careers?|openings?|positions?|roles?|employment|apply|vacanc)", re.I
    )
    _NOISE_TEXT = re.compile(
        r"^(?:apply(?: now)?|learn more|read more|view(?: all| more)?|back|home|careers?|jobs?|"
        r"contact(?: us)?|about(?: us)?|privacy|terms|login|sign in|menu|search)$",
        re.I,
    )

    def __init__(self, page_url: str, html: str) -> None:
        super().__init__()
        self.page_url = page_url
        self.page_title: str | None = None
        self.json_ld_jobs: list[dict[str, object]] = []
        self.links: list[tuple[str, str]] = []
        self.headings: list[str] = []
        self._in_title = False
        self._title_buf: list[str] = []
        self._in_ld_json = False
        self._ld_buf: list[str] = []
        self._skip = 0
        self._href: str | None = None
        self._link_buf: list[str] = []
        self._heading_buf: list[str] | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        attr_map = dict(attrs)
        if tag == "title":
            self._in_title = True
            self._title_buf = []
            return
        if tag == "script":
            self._skip += 1
            if (attr_map.get("type") or "").lower().startswith("application/ld+json"):
                self._in_ld_json = True
                self._ld_buf = []
            return
        if tag in {"style", "noscript", "template", "svg"}:
            self._skip += 1
            return
        if self._skip:
            return
        if tag == "a" and attr_map.get("href"):
            self._href = attr_map["href"]
            self._link_buf = []
        elif tag in {"h2", "h3", "h4"}:
            self._heading_buf = []

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_buf.append(data)
        if self._in_ld_json:
            self._ld_buf.append(data)
        if self._skip:
            return
        if self._href is not None:
            self._link_buf.append(data)
        if self._heading_buf is not None:
            self._heading_buf.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag == "title" and self._in_title:
            self._in_title = False
            title = " ".join("".join(self._title_buf).split())
            if title:
                self.page_title = title
            return
        if tag == "script":
            self._skip = max(0, self._skip - 1)
            if self._in_ld_json:
                self._in_ld_json = False
                self._consume_ld("".join(self._ld_buf))
            return
        if tag in {"style", "noscript", "template", "svg"}:
            self._skip = max(0, self._skip - 1)
            return
        if self._skip:
            return
        if tag == "a" and self._href is not None:
            text = " ".join("".join(self._link_buf).split())
            href = urljoin(self.page_url, self._href)
            if text and len(text) >= 3 and not self._NOISE_TEXT.match(text):
                if self._JOB_HREF.search(urlsplit(href).path):
                    self.links.append((text, href))
            self._href = None
            self._link_buf = []
        elif tag in {"h2", "h3", "h4"} and self._heading_buf is not None:
            heading = " ".join("".join(self._heading_buf).split())
            if heading and len(heading) >= 3 and not self._NOISE_TEXT.match(heading):
                self.headings.append(heading)
            self._heading_buf = None

    def _consume_ld(self, raw: str) -> None:
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            return
        stack: list[object] = [payload]
        while stack:
            item = stack.pop()
            if isinstance(item, list):
                stack.extend(item)
            elif isinstance(item, dict):
                kind = item.get("@type")
                is_job = kind == "JobPosting" or (
                    isinstance(kind, list) and "JobPosting" in kind
                )
                if is_job and isinstance(item.get("title"), str) and item["title"].strip():
                    self.json_ld_jobs.append(item)
                graph = item.get("@graph")
                if isinstance(graph, list):
                    stack.extend(graph)

    def postings(self) -> tuple[str, list[JobPosting]]:
        host = (urlsplit(self.page_url).hostname or "").lower()
        employer = self.page_title or host
        jobs: list[JobPosting] = []
        seen: set[tuple[str, str]] = set()
        for entry in self.json_ld_jobs:
            title = " ".join(str(entry.get("title") or "").split())
            if not title:
                continue
            raw_url = entry.get("url")
            job_url = (
                urljoin(self.page_url, raw_url)
                if isinstance(raw_url, str) and raw_url.strip()
                else self.page_url
            )
            org_raw = entry.get("hiringOrganization")
            org_name = (
                str(org_raw.get("name") or "").strip()
                if isinstance(org_raw, dict)
                else (str(org_raw).strip() if isinstance(org_raw, str) else "")
            ) or employer
            key = (title.casefold(), job_url)
            if key in seen:
                continue
            seen.add(key)
            attrs: dict[str, JsonValue] = {"extraction": "json_ld"}
            employment_type = entry.get("employmentType")
            if isinstance(employment_type, str):
                attrs["employment_type"] = employment_type
            date_posted = entry.get("datePosted")
            if isinstance(date_posted, str):
                attrs["date_posted"] = date_posted
            jobs.append(
                JobPosting(
                    provider="employer-pages",
                    id="employer-pages:"
                    + hashlib.sha256(f"{job_url}\n{title}".encode()).hexdigest()[:24],
                    title=title,
                    url=job_url,
                    organization=org_name,
                    identifiers={"employer_host": host},
                    attributes=attrs,
                )
            )
        if not jobs:
            for title, job_url in self.links:
                key = (title.casefold(), job_url)
                if key in seen:
                    continue
                seen.add(key)
                jobs.append(
                    JobPosting(
                        provider="employer-pages",
                        id="employer-pages:"
                        + hashlib.sha256(f"{job_url}\n{title}".encode()).hexdigest()[:24],
                        title=title,
                        url=job_url,
                        organization=employer,
                        identifiers={"employer_host": host},
                        attributes={"extraction": "job_link"},
                    )
                )
        if not jobs:
            for title in self.headings:
                key = (title.casefold(), self.page_url)
                if key in seen:
                    continue
                seen.add(key)
                jobs.append(
                    JobPosting(
                        provider="employer-pages",
                        id="employer-pages:"
                        + hashlib.sha256(f"{self.page_url}\n{title}".encode()).hexdigest()[:24],
                        title=title,
                        url=self.page_url,
                        organization=employer,
                        identifiers={"employer_host": host},
                        attributes={"extraction": "heading"},
                    )
                )
        return employer, jobs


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
        none_open = re.search(
            r"\bno (?:current )?(?:job )?openings\b|\bnot (?:currently )?hiring\b", self.text
        )
        if (
            none_open
            and not self.titles
            and not self._depth
            and "application for employment" in self.text
        ):
            return []
        if (
            "current job openings" not in self.text
            or "application for employment" not in self.text
            or self._depth
            or not self.titles
            or not all(self.titles)
            or len(set(self.titles)) != len(self.titles)
            or none_open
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


class _NoticePage(HTMLParser):
    """Read a staffing statement only from the employer's own visible paragraphs."""

    def __init__(self, html: str) -> None:
        super().__init__()
        self.blocks: list[str] = []
        self._skip = 0
        self._text: list[str] | None = None
        self.feed(html)
        self.close()

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in ("script", "style", "form", "template", "noscript"):
            self._skip += 1
        if not self._skip and tag in ("h1", "p"):
            self._text = []

    def handle_data(self, data: str) -> None:
        if self._text is not None and not self._skip:
            self._text.append(data)

    def handle_endtag(self, tag: str) -> None:
        if tag in ("script", "style", "form", "template", "noscript"):
            self._skip = max(0, self._skip - 1)
        if not self._skip and tag in ("h1", "p") and self._text is not None:
            self.blocks.append(" ".join(" ".join(self._text).split()))
            self._text = None

    def statement(self, site: NoticeSite, office: _NoticePage) -> str:
        identity = f"Contact {site.name} DBA {site.trading_name}"
        address = f"{site.street} {site.city}, IL {site.postal_code}"
        if identity not in office.blocks or address not in office.blocks:
            raise UpstreamError("Cannot confirm the registered operator and office on this site")
        employer = re.escape(site.trading_name.replace("&", "and"))
        statement = re.compile(
            rf"^{employer} is (?:not )?(?:currently )?hiring(?: at this time)?[.!]", re.I
        )
        matches = [m[0] for text in self.blocks if (m := statement.match(text))]
        if "Employment" not in self.blocks or len(matches) != 1:
            raise UpstreamError("No unambiguous hiring statement from the expected employer")
        return matches[0]


async def _notice(http: HttpGateway, key: str) -> AdapterResult:
    site = NOTICES[key]
    notice = await http.get(site.url, allowed_hosts=(site.host,))
    ensure_success(notice, provider="employer-pages")
    office = await http.get(urljoin(site.url, site.office_path), allowed_hosts=(site.host,))
    ensure_success(office, provider="employer-pages")
    text = _NoticePage(notice.text).statement(site, _NoticePage(office.text))
    doc = Document(
        provider="employer-pages",
        id=f"employer-pages:notice:{key}",
        title=f"{site.name} employment notice",
        url=notice.source_url(),
        content=text,
        document_type="employment_notice",
        identifiers={"employer_host": site.host},
        attributes={
            "organization": site.name,
            "trading_name": site.trading_name,
            "business_street": site.street,
            "business_city": site.city,
            "business_postal_code": site.postal_code,
            "office_url": office.source_url(),
        },
    )
    return AdapterResult(
        data={
            "employer": site.name,
            "notice": text,
            "limitations": "Employer statement without a posting date. It is not a job listing.",
        },
        source_urls=[notice.source_url(), office.source_url()],
        primitives=[doc],
        attribution=site.name,
    )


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
                "First-party listings with public application links and separate hiring notices."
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
                CapabilityDescriptor(
                    id="jobs.from_url",
                    summary="Read openings directly from a careers page URL.",
                    input_model=CareerUrlOptions,
                ),
                CapabilityDescriptor(
                    id="hiring.notice",
                    summary="Read a published hiring statement and confirm the employer's office.",
                    input_model=NoticeOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"jobs.list", "jobs.from_url", "hiring.notice"}

    def configured_options(self) -> dict[str, list[str]]:
        return {"employer": sorted(SITES)}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "hiring.notice" and isinstance(options, NoticeOptions):
            return await _notice(self.http, options.site)
        if capability_id == "jobs.from_url" and isinstance(options, CareerUrlOptions):
            response = await self.http.get(
                options.url,
                allowed_hosts=("*",),
                allow_http=True,
            )
            ensure_success(response, provider=self.provider_id)
            html = ensure_readable_html(response, context=f"{self.provider_id} ({options.url})")
            employer, jobs = _GenericCareersParser(response.url, html).postings()
            url_items: list[JsonValue] = [
                {"id": job.id, "title": job.title, "url": job.url} for job in jobs
            ]
            return AdapterResult(
                data={
                    "employer": employer,
                    "url": response.source_url(),
                    "jobs": url_items,
                    "count": len(jobs),
                },
                primitives=list[Primitive](jobs),
                source_urls=[response.source_url()],
                attribution=employer,
            )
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
                    if jobs
                    else "The page lists no open roles. This does not establish staffing levels."
                ),
            },
            primitives=list[Primitive](jobs),
            source_urls=sources,
            attribution=site.name,
        )
