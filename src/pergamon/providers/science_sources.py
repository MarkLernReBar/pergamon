"""Additional research & health metadata: OSTI, NIH RePORTER, bioRxiv, OpenAIRE,
PLOS, OpenCitations, WHO GHO and OSF."""

from __future__ import annotations

from datetime import date
from typing import Literal, cast
from urllib.parse import quote

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    int_value,
    number_value,
    parse_datetime,
    primitive_id,
    text_value,
)
from pergamon.primitives import Award, Entity, Primitive, Publication
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, unread_note

OSTI_HOSTS = ("www.osti.gov",)
REPORTER_HOSTS = ("api.reporter.nih.gov",)
BIORXIV_HOSTS = ("api.biorxiv.org",)
OPENAIRE_HOSTS = ("api.openaire.eu",)
PLOS_HOSTS = ("api.plos.org",)
OPENCITATIONS_HOSTS = ("opencitations.net", "api.opencitations.net")
WHO_HOSTS = ("ghoapi.azureedge.net",)
OSF_HOSTS = ("api.osf.io",)

_OCI_URL = "https://opencitations.net/citation/{oci}"


def _safe_list(value: JsonValue | None) -> list[JsonValue]:
    return value if isinstance(value, list) else []


def _str_list(value: JsonValue | None) -> list[JsonValue]:
    if not isinstance(value, list):
        return []
    return [cast(JsonValue, str(item)) for item in value if item is not None and str(item).strip()]


def _date_text(day: date) -> str:
    return day.strftime("%Y-%m-%d")


class OstiSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=10_000)
    author: str | None = Field(default=None, min_length=2, max_length=120)
    subject: str | None = Field(default=None, min_length=2, max_length=120)


class OstiAdapter(SourceAdapter):
    provider_id = "osti"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DOE OSTI",
            description="Search the Department of Energy's Office of Scientific and Technical "
            "Information bibliographic records of DOE-funded research publications.",
            homepage="https://www.osti.gov",
            license="U.S. Government public domain metadata; OSTI terms apply",
            attribution="U.S. Department of Energy Office of Scientific and Technical Information",
            capabilities=(
                CapabilityDescriptor(
                    id="records.search",
                    summary="Search DOE R&D records by free-text query, author, or subject term.",
                    input_model=OstiSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"records.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "records.search":
            return await self._search(cast(OstiSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: OstiSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "q": options.query,
            "rows": options.limit,
            "page": options.offset,
        }
        if options.author:
            params["author"] = options.author
        if options.subject:
            params["subject"] = options.subject
        result = await self._http.get(
            "https://www.osti.gov/api/v1/records",
            allowed_hosts=OSTI_HOSTS,
            params=params,
            headers={"Accept": "application/json"},
        )
        ensure_success(result, provider=self.provider_id)
        body = result.json()
        items = as_list(body, context="OSTI records")
        records = [record for record in map(_osti_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the OSTI answer")
        return AdapterResult(
            data={"query": options.query, "records": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_osti_primitives(records),
            attribution="U.S. Department of Energy Office of Scientific and Technical Information",
        )


def _osti_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or not item.get("osti_id"):
        return None
    links = as_list(item.get("links")) or []
    landing = next(
        (
            text_value((as_dict(link) or {}).get("rel"))
            for link in links
            if (as_dict(link) or {}).get("rel")
        ),
        None,
    )
    return {
        "osti_id": text_value(item.get("osti_id")),
        "title": text_value(item.get("title")),
        "description": text_value(item.get("description")),
        "authors": _str_list(item.get("authors")),
        "doi": text_value(item.get("doi")),
        "journal": text_value(item.get("journal_name")),
        "publication_date": text_value(item.get("publication_date")),
        "subjects": _str_list(item.get("subjects")),
        "research_orgs": _str_list(item.get("research_orgs")),
        "sponsor_orgs": _str_list(item.get("sponsor_orgs")),
        "product_type": text_value(item.get("product_type")),
        "url": landing or f"https://www.osti.gov/biblio/{text_value(item.get('osti_id'))}",
    }


def _osti_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        title = record.get("title") or record.get("description")
        primitives.append(
            Publication(
                id=primitive_id("osti", record.get("osti_id")),
                provider="osti",
                title=str(title or record["osti_id"]),
                summary=text_value(record.get("description")),
                url=text_value(record.get("url")),
                doi=text_value(record.get("doi")),
                venue=text_value(record.get("journal")),
                authors=_str_list(record.get("authors")),
                published_at=parse_datetime(record.get("publication_date")),
                labels=_str_list(record.get("subjects"))[:8],
                identifiers={
                    "osti_id": str(record["osti_id"]),
                    **({"doi": str(record["doi"])} if record.get("doi") else {}),
                },
            )
        )
    return primitives


class ReporterSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=400)
    limit: int = Field(default=25, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=200_000)
    fiscal_year: int | None = Field(default=None, ge=1972, le=2100)


class ReporterAdapter(SourceAdapter):
    provider_id = "nih-reporter"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NIH RePORTER",
            description="Search the NIH RePORTER database of funded NIH biomedical research "
            "grant projects and awards.",
            homepage="https://reporter.nih.gov",
            license="U.S. Government public domain metadata; NIH RePORTER terms apply",
            attribution="NIH Research Portfolio Online Reporting Tools (RePORTER)",
            capabilities=(
                CapabilityDescriptor(
                    id="projects.search",
                    summary="Search funded NIH grant projects by search phrase and fiscal year.",
                    input_model=ReporterSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"projects.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "projects.search":
            return await self._search(cast(ReporterSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: ReporterSearchOptions) -> AdapterResult:
        criteria: dict[str, JsonValue] = {
            "advanced_text_search": {
                "operator": "and",
                "search_field": "projecttitle",
                "search_text": options.query,
            },
        }
        if options.fiscal_year is not None:
            criteria["fiscal_years"] = [options.fiscal_year]
        result = await self._http.post_json(
            "https://api.reporter.nih.gov/v2/projects/search",
            allowed_hosts=REPORTER_HOSTS,
            json_body={"criteria": criteria, "limit": options.limit, "offset": options.offset},
            headers={"Accept": "application/json"},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="RePORTER response")
        meta = as_dict(body.get("meta")) or {}
        items = as_list(body.get("results"))
        if items is None:
            raise UpstreamError("RePORTER response has no results array")
        records = [record for record in map(_reporter_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the RePORTER answer")
        total = int_value(meta.get("total"))
        return AdapterResult(
            data={"query": options.query, "projects": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.offset + len(items))
                if items and total and options.offset + len(items) < total
                else None,
                total=total,
            ),
            primitives=_reporter_primitives(records),
            attribution="NIH Research Portfolio Online Reporting Tools (RePORTER)",
        )


def _reporter_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or item.get("appl_id") is None:
        return None
    appl_id = text_value(item.get("appl_id")) or (
        str(appl_number) if (appl_number := int_value(item.get("appl_id"))) is not None else None
    )
    pis = _safe_list(item.get("principal_investigators"))
    names = [
        str(text_value((as_dict(pi) or {}).get("full_name")))
        for pi in pis
        if text_value((as_dict(pi) or {}).get("full_name"))
    ]
    return {
        "appl_id": appl_id,
        "project_number": text_value(item.get("project_num")),
        "title": text_value(item.get("project_title")),
        "abstract": text_value(item.get("abstract_text")),
        "organization": text_value((as_dict(item.get("organization")) or {}).get("org_name")),
        "city": text_value((as_dict(item.get("organization")) or {}).get("org_city")),
        "award_amount": number_value(item.get("award_amount")),
        "fiscal_year": int_value(item.get("fiscal_year")),
        "start_date": text_value(item.get("project_start_date")),
        "end_date": text_value(item.get("project_end_date")),
        "project_terms": _str_list(item.get("project_terms")),
        "investigators": cast(JsonValue, names),
        "url": f"https://reporter.nih.gov/project-details/{appl_id}",
    }


def _reporter_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        org = record.get("organization")
        primitives.append(
            Award(
                id=primitive_id("nih-reporter", record.get("appl_id")),
                provider="nih-reporter",
                title=str(
                    record.get("title")
                    or record.get("project_number")
                    or f"NIH project {record.get('appl_id')}"
                ),
                summary=text_value(record.get("abstract")),
                url=text_value(record.get("url")),
                recipient_name=str(org) if org else "Unknown recipient",
                recipient_location=text_value(record.get("city")),
                amount=number_value(record.get("award_amount")),
                currency="USD",
                awarding_agency="NIH",
                start_date=parse_datetime(record.get("start_date")),
                end_date=parse_datetime(record.get("end_date")),
                identifiers={
                    "appl_id": str(record["appl_id"]),
                    **(
                        {"project_number": str(record["project_number"])}
                        if record.get("project_number")
                        else {}
                    ),
                },
                labels=_str_list(record.get("project_terms"))[:8],
            )
        )
    return primitives


class BiorxivListOptions(BaseModel, extra="forbid"):
    server: Literal["bioRxiv", "medRxiv"] = "bioRxiv"
    from_date: date
    to_date: date
    cursor: int = Field(default=0, ge=0, le=10_000)
    count: int = Field(default=30, ge=1, le=100)

    @model_validator(mode="after")
    def _window(self) -> BiorxivListOptions:
        if self.to_date < self.from_date:
            raise ValueError("to_date must not be before from_date")
        if (self.to_date - self.from_date).days > 366:
            raise ValueError("date window must be 366 days or less")
        return self


class BiorxivAdapter(SourceAdapter):
    provider_id = "biorxiv"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="bioRxiv / medRxiv",
            description="Browse preprint metadata from the bioRxiv and medRxiv preprint servers "
            "by submission date window.",
            homepage="https://www.biorxiv.org",
            license="Preprint metadata; bioRxiv/medRxiv content under the authors' chosen licenses",
            attribution="Cold Spring Harbor Laboratory bioRxiv / medRxiv preprint servers",
            capabilities=(
                CapabilityDescriptor(
                    id="preprints.list",
                    summary="List biology (bioRxiv) or medical (medRxiv) preprints posted "
                    "within a date window.",
                    input_model=BiorxivListOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"preprints.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "preprints.list":
            return await self._list(cast(BiorxivListOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _list(self, options: BiorxivListOptions) -> AdapterResult:
        server = options.server.lower()
        interval = f"{_date_text(options.from_date)}/{_date_text(options.to_date)}"
        url = (
            f"https://api.biorxiv.org/details/{server}/{interval}/{options.cursor}/{options.count}"
        )
        result = await self._http.get(url, allowed_hosts=BIORXIV_HOSTS)
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="bioRxiv response")
        messages = as_list(body.get("messages")) or []
        message = (as_dict(messages[0]) or {}) if messages else {}
        status = text_value(message.get("status"))
        # "no posts found" is how the publisher says that a date window is empty.
        if status and status not in ("ok", "no posts found"):
            raise UpstreamError(f"bioRxiv returned status {status}")
        items = as_list(body.get("collection"))
        if items is None:
            raise UpstreamError("bioRxiv response has no collection array")
        records = [record for record in map(_biorxiv_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the bioRxiv answer")
        total = int_value(message.get("total"))
        return AdapterResult(
            data={
                "server": str(options.server),
                "interval": interval,
                "cursor": options.cursor,
                "preprints": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(next_cursor=None, total=total) if total is not None else None,
            primitives=_biorxiv_primitives(records),
            attribution="Cold Spring Harbor Laboratory bioRxiv / medRxiv preprint servers",
        )


def _biorxiv_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or not item.get("doi"):
        return None
    return {
        "doi": text_value(item.get("doi")),
        "title": text_value(item.get("title")),
        "abstract": text_value(item.get("abstract")),
        "authors": _str_list(item.get("authors")),
        "date": text_value(item.get("date")),
        "category": text_value(item.get("category")),
        "server": text_value(item.get("server")),
        "version": text_value(item.get("version")),
        "published": text_value(item.get("published")),
        "url": f"https://doi.org/{text_value(item.get('doi'))}",
    }


def _biorxiv_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        primitives.append(
            Publication(
                id=primitive_id("biorxiv", record.get("doi")),
                provider="biorxiv",
                title=str(record.get("title") or record["doi"]),
                abstract=text_value(record.get("abstract")),
                doi=text_value(record.get("doi")),
                venue=str(options_venue(record)),
                authors=_str_list(record.get("authors"))[:50],
                published_at=parse_datetime(record.get("date")),
                url=text_value(record.get("url")),
                labels=[str(record["category"])] if record.get("category") else [],
                identifiers={"doi": str(record["doi"])},
            )
        )
    return primitives


def options_venue(record: dict[str, JsonValue]) -> str:
    return "medRxiv" if str(record.get("server") or "").lower() == "medrxiv" else "bioRxiv"


class OpenAireSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=300)
    page: int = Field(default=1, ge=1, le=10_000)
    page_size: int = Field(default=25, ge=1, le=100)
    product_type: Literal["publication", "dataset", "software", "other"] | None = None


class OpenAireAdapter(SourceAdapter):
    provider_id = "openaire"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenAIRE Graph",
            description="Search the OpenAIRE Graph of linked European research publications, "
            "datasets and software.",
            homepage="https://graph.openaire.eu",
            license="CC BY 4.0 / NC (OpenAIRE Graph metadata)",
            attribution="OpenAIRE Graph",
            capabilities=(
                CapabilityDescriptor(
                    id="research.search",
                    summary="Search European research products by keywords, type and page.",
                    input_model=OpenAireSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"research.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "research.search":
            return await self._search(cast(OpenAireSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: OpenAireSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "search": options.query,
            "page": options.page,
            "pageSize": options.page_size,
        }
        if options.product_type:
            params["type"] = options.product_type
        result = await self._http.get(
            "https://api.openaire.eu/graph/v2/researchProducts",
            allowed_hosts=OPENAIRE_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="OpenAIRE response")
        header = as_dict(body.get("header")) or {}
        items = as_list(body.get("results"))
        if items is None:
            raise UpstreamError("OpenAIRE response has no results array")
        records = [record for record in map(_openaire_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the OpenAIRE answer")
        total = int_value(header.get("numFound"))
        return AdapterResult(
            data={"query": options.query, "products": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(next_cursor=None, total=total) if total is not None else None,
            primitives=_openaire_primitives(records),
            attribution="OpenAIRE Graph",
            license="CC BY 4.0 / NC (OpenAIRE Graph metadata)",
        )


def _openaire_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None:
        return None
    identifier = text_value(item.get("id"))
    if not identifier:
        return None
    names: list[str] = []
    for author in (as_dict(author) or {} for author in _safe_list(item.get("authors"))):
        full = text_value(author.get("fullName"))
        if full:
            names.append(str(full))
    pids = _safe_list(item.get("pids"))
    doi = next(
        (
            text_value(pid.get("value"))
            for pid in (as_dict(pid) or {} for pid in pids)
            if text_value(pid.get("scheme")) == "doi"
        ),
        None,
    )
    return {
        "id": identifier,
        "title": text_value(item.get("mainTitle")),
        "description": text_value(item.get("description")),
        "authors": cast(JsonValue, names),
        "doi": doi,
        "type": text_value(item.get("type")),
        "publication_date": text_value(item.get("publicationDate")),
        "publisher": text_value(item.get("publisher")),
        "open_access": text_value(item.get("bestOpenAccessRight"))
        or text_value(item.get("openAccessColor")),
        "url": f"https://explore.openaire.eu/search/find?objectId={quote(identifier, safe='')}",
    }


def _openaire_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        primitives.append(
            Publication(
                id=primitive_id("openaire", record.get("id")),
                provider="openaire",
                title=str(record.get("title") or record["id"]),
                abstract=text_value(record.get("description")),
                authors=_str_list(record.get("authors"))[:100],
                doi=text_value(record.get("doi")),
                venue=text_value(record.get("publisher")),
                published_at=parse_datetime(record.get("publication_date")),
                url=text_value(record.get("url")),
                labels=[str(record["type"])] if record.get("type") else [],
                identifiers={"openaire_id": str(record["id"])},
            )
        )
    return primitives


class PlosSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=300)
    limit: int = Field(default=10, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=100_000)
    journal: Literal["PLoS ONE", "PLoS Biology", "PLoS Medicine", "PLoS Genetics"] | None = None


class PlosAdapter(SourceAdapter):
    provider_id = "plos"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="PLOS",
            description="Search article metadata across the Public Library of Science journals.",
            homepage="https://api.plos.org",
            license="Article metadata; PLOS content CC BY and similar open licenses",
            attribution="Public Library of Science (PLOS)",
            capabilities=(
                CapabilityDescriptor(
                    id="articles.search",
                    summary="Search articles from open-access publisher PLOS by title or keyword.",
                    input_model=PlosSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"articles.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "articles.search":
            return await self._search(cast(PlosSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: PlosSearchOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "q": options.query,
            "rows": options.limit,
            "start": options.offset,
            "wt": "json",
            "fl": "id,title,journal,publication_date,article_type,"
            "author_display,abstract,subject,doi_display",
        }
        if options.journal:
            params["fq"] = f'journal:"{options.journal}"'
        result = await self._http.get(
            "https://api.plos.org/search", allowed_hosts=PLOS_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="PLOS response")
        response = as_object(body.get("response"), context="PLOS response block")
        items = as_list(response.get("docs"))
        if items is None:
            raise UpstreamError("PLOS response has no docs array")
        records = [record for record in map(_plos_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the PLOS answer")
        total = int_value(response.get("numFound"))
        return AdapterResult(
            data={"query": options.query, "articles": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(next_cursor=None, total=total) if total is not None else None,
            primitives=_plos_primitives(records),
            attribution="Public Library of Science (PLOS)",
        )


def _plos_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or not item.get("id"):
        return None
    return {
        "doi": text_value(item.get("id")),
        "title": text_value(item.get("title")),
        "abstract": text_value(item.get("abstract")),
        "authors": _str_list(item.get("author_display")),
        "journal": text_value(item.get("journal")),
        "publication_date": text_value(item.get("publication_date")),
        "article_type": text_value(item.get("article_type")),
        "subjects": _str_list(item.get("subject")),
        "url": f"https://doi.org/{text_value(item.get('id'))}",
    }


def _plos_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        primitives.append(
            Publication(
                id=primitive_id("plos", record.get("doi")),
                provider="plos",
                title=str(record.get("title") or record["doi"]),
                abstract=text_value(record.get("abstract")),
                doi=text_value(record.get("doi")),
                venue=text_value(record.get("journal")),
                authors=_str_list(record.get("authors"))[:100],
                published_at=parse_datetime(record.get("publication_date")),
                url=text_value(record.get("url")),
                labels=_str_list(record.get("subjects"))[:8],
                identifiers={"doi": str(record["doi"])},
            )
        )
    return primitives


class OpenCitationsOptions(BaseModel, extra="forbid"):
    doi: str = Field(pattern=r"^10\.\d{4,9}/\S+$", max_length=200)
    limit: int = Field(default=50, ge=1, le=500)


class OpenCitationsAdapter(SourceAdapter):
    provider_id = "opencitations"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="OpenCitations COCI",
            description="List the works cited by or citing a DOI using the Open Citation "
            "Index citation metadata.",
            homepage="https://opencitations.net",
            license="CC0 1.0 (OpenCitations data)",
            attribution="OpenCitations - OpenCitations COCI dataset",
            capabilities=(
                CapabilityDescriptor(
                    id="citations.list",
                    summary="List citation records where a DOI is cited or cites another DOI.",
                    input_model=OpenCitationsOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"citations.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "citations.list":
            return await self._citations(cast(OpenCitationsOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _citations(self, options: OpenCitationsOptions) -> AdapterResult:
        url = f"https://opencitations.net/index/coci/api/v1/citations/{quote(options.doi, safe='')}"
        result = await self._http.get(url, allowed_hosts=OPENCITATIONS_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"No citation records found for DOI {options.doi}")
        ensure_success(result, provider=self.provider_id)
        items = as_list(result.json(), context="OpenCitations response")
        records = [record for record in map(_oci_record, items) if record is not None]
        skipped = len(items) - len(records)
        note = unread_note(skipped, len(items), context="the OpenCitations answer")
        records = records[: options.limit]
        return AdapterResult(
            data={"doi": options.doi, "citations": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_oci_primitives(records),
            attribution="OpenCitations - OpenCitations COCI dataset",
            license="CC0 1.0 (OpenCitations data)",
        )


def _oci_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or not item.get("oci"):
        return None
    return {
        "oci": text_value(item.get("oci")),
        "citing": text_value(item.get("citing")),
        "cited": text_value(item.get("cited")),
        "creation": text_value(item.get("creation")),
        "timespan": text_value(item.get("timespan")),
        "journal_sc": text_value(item.get("journal_sc")),
        "author_sc": text_value(item.get("author_sc")),
        "url": _OCI_URL.format(oci=quote(str(item.get("oci")), safe="")),
    }


def _oci_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        oci = str(record["oci"])
        primitives.append(
            Entity(
                id=primitive_id("opencitations", oci),
                provider="opencitations",
                entity_type="citation",
                title=oci,
                name=oci,
                summary=f"{record.get('citing')} cites {record.get('cited')}",
                url=text_value(record.get("url")),
                published_at=parse_datetime(record.get("creation")),
                identifiers={"oci": oci},
                attributes=dict(record),
            )
        )
    return primitives


class WhoIndicatorOptions(BaseModel, extra="forbid"):
    query: str | None = Field(default=None, min_length=2, max_length=120)
    limit: int = Field(default=25, ge=1, le=200)


class WhoGhoAdapter(SourceAdapter):
    provider_id = "who-gho"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="WHO Global Health Observatory",
            description="List health indicator definitions from the WHO Global Health "
            "Observatory (GHO) indicator catalogue.",
            homepage="https://www.who.int/data/gho",
            license="WHO data terms of use (aggregated public health statistics)",
            attribution="World Health Organization Global Health Observatory",
            capabilities=(
                CapabilityDescriptor(
                    id="indicators.list",
                    summary="List GHO health indicators filtered by name keyword.",
                    input_model=WhoIndicatorOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"indicators.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "indicators.list":
            return await self._indicators(cast(WhoIndicatorOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _indicators(self, options: WhoIndicatorOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {}
        if options.query:
            needle = options.query.replace("'", "''")
            params["$filter"] = f"contains(IndicatorName,'{needle}')"
        result = await self._http.get(
            "https://ghoapi.azureedge.net/api/INDICATOR",
            allowed_hosts=WHO_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="WHO GHO response")
        items = as_list(body.get("value"))
        if items is None:
            raise UpstreamError("WHO GHO response has no value array")
        records = [record for record in map(_who_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the WHO GHO answer")
        records = records[: options.limit]
        return AdapterResult(
            data={"query": options.query, "indicators": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_who_primitives(records),
            attribution="World Health Organization Global Health Observatory",
        )


def _who_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None or not item.get("IndicatorCode"):
        return None
    return {
        "code": text_value(item.get("IndicatorCode")),
        "name": text_value(item.get("IndicatorName")),
        "language": text_value(item.get("Language")),
        "url": (
            "https://www.who.int/data/gho/data/indicators/"
            f"indicator-details/{quote(str(item.get('IndicatorCode')), safe='')}"
        ),
    }


def _who_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        primitives.append(
            Entity(
                id=primitive_id("who-gho", record.get("code")),
                provider="who-gho",
                entity_type="health indicator",
                name=str(record.get("name") or record["code"]),
                title=str(record.get("name") or record["code"]),
                url=text_value(record.get("url")),
                identifiers={"indicator_code": str(record["code"])},
                attributes=dict(record),
            )
        )
    return primitives


class OsfSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=200)
    limit: int = Field(default=10, ge=1, le=50)


class OsfAdapter(SourceAdapter):
    provider_id = "osf"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Open Science Framework",
            description="Search public OSF project repositories by title or description.",
            homepage="https://osf.io",
            license="OSF project metadata; individual projects under their own licenses",
            attribution="Center for Open Science - Open Science Framework",
            capabilities=(
                CapabilityDescriptor(
                    id="projects.search",
                    summary="Search public research project repositories by title keyword.",
                    input_model=OsfSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"projects.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "projects.search":
            return await self._search(cast(OsfSearchOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: OsfSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.osf.io/v2/nodes/",
            allowed_hosts=OSF_HOSTS,
            params={
                "filter[title]": options.query,
                "page[size]": options.limit,
            },
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="OSF response")
        items = as_list(body.get("data"))
        if items is None:
            raise UpstreamError("OSF response has no data array")
        records = [record for record in map(_osf_record, items) if record is not None]
        note = unread_note(len(items) - len(records), len(items), context="the OSF answer")
        return AdapterResult(
            data={"query": options.query, "projects": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_osf_primitives(records),
            attribution="Center for Open Science - Open Science Framework",
        )


def _osf_record(value: JsonValue) -> dict[str, JsonValue] | None:
    item = as_dict(value)
    if item is None:
        return None
    identifier = text_value(item.get("id"))
    attributes = as_dict(item.get("attributes")) or {}
    if not identifier and not attributes.get("title"):
        return None
    links = as_dict(item.get("links")) or {}
    return {
        "id": identifier,
        "title": text_value(attributes.get("title")),
        "description": text_value(attributes.get("description")),
        "category": text_value(attributes.get("category")),
        "date_created": text_value(attributes.get("date_created")),
        "date_modified": text_value(attributes.get("date_modified")),
        "tags": _str_list(attributes.get("tags")),
        "public": attributes.get("public"),
        "url": text_value(links.get("html")),
    }


def _osf_primitives(records: list[dict[str, JsonValue]]) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        title = record.get("title") or record.get("id")
        primitives.append(
            Entity(
                id=primitive_id("osf", record.get("id")),
                provider="osf",
                entity_type="research project",
                name=str(title or record["id"]),
                title=str(title or record["id"]),
                summary=text_value(record.get("description")),
                url=text_value(record.get("url")),
                published_at=parse_datetime(record.get("date_created")),
                updated_at=parse_datetime(record.get("date_modified")),
                labels=_str_list(record.get("tags"))[:8],
                identifiers={**({"osf_id": str(record["id"])} if record.get("id") else {})},
            )
        )
    return primitives


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        OstiAdapter(http),
        ReporterAdapter(http),
        BiorxivAdapter(http),
        OpenAireAdapter(http),
        PlosAdapter(http),
        OpenCitationsAdapter(http),
        WhoGhoAdapter(http),
        OsfAdapter(http),
    ]
