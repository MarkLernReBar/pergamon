from __future__ import annotations

import asyncio
import re
from typing import Literal, cast
from xml.etree.ElementTree import Element, ParseError

from defusedxml import ElementTree as SafeElementTree
from defusedxml.common import DefusedXmlException
from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, if_read, optional_int, unread_note

ATOM_NS = {
    "atom": "http://www.w3.org/2005/Atom",
    "arxiv": "http://arxiv.org/schemas/atom",
    "opensearch": "http://a9.com/-/spec/opensearch/1.1/",
}


class PubMedSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)


class PubMedGetOptions(BaseModel):
    pmid: str = Field(pattern=r"^\d{1,9}$")


class EuropePMCSearchOptions(BaseModel):
    result_type: Literal["core", "lite"] = Field(
        default="core", description="Use lite for citation metadata, core for abstracts."
    )
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    cursor: str = Field(default="*", max_length=200)


class EuropePMCGetOptions(BaseModel):
    source: str = Field(default="MED", pattern=r"^[A-Z]{3,12}$")
    id: str = Field(min_length=2, max_length=80)


class ArxivSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=10, ge=1, le=100)
    start: int = Field(default=0, ge=0, le=10_000)
    sort_by: Literal["relevance", "lastUpdatedDate", "submittedDate"] = "relevance"
    sort_order: Literal["ascending", "descending"] = "descending"


class ArxivGetOptions(BaseModel):
    id: str = Field(min_length=3, max_length=120)


class PubMedAdapter(SourceAdapter):
    provider_id = "pubmed"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="PubMed and PMC",
            description="Search PubMed and retrieve document summaries and abstracts from NCBI.",
            homepage="https://pubmed.ncbi.nlm.nih.gov",
            license="NCBI data use policies; article licenses vary",
            attribution="U.S. National Library of Medicine",
            capabilities=(
                CapabilityDescriptor(
                    id="articles.search",
                    summary="Search PubMed biomedical literature and return article summaries.",
                    input_model=PubMedSearchOptions,
                ),
                CapabilityDescriptor(
                    id="articles.get",
                    summary="Get one PubMed summary and abstract by PMID.",
                    input_model=PubMedGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "articles.search":
            return await self._search(cast(PubMedSearchOptions, options))
        if capability_id == "articles.get":
            return await self._get(cast(PubMedGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: PubMedSearchOptions) -> AdapterResult:
        search = await self._http.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi",
            allowed_hosts=("eutils.ncbi.nlm.nih.gov",),
            params={
                "db": "pubmed",
                "term": options.query,
                "retmode": "json",
                "retmax": options.limit,
                "retstart": options.offset,
            },
        )
        ensure_success(search, provider=self.provider_id)
        search_payload = as_object(search.json(), context="PubMed search")
        search_result = as_object(search_payload.get("esearchresult"), context="PubMed result")
        listed = as_list(search_result.get("idlist"), context="PubMed ids")
        ids = [value for value in listed if isinstance(value, str)]
        unread_note(len(listed) - len(ids), len(listed), context="the PubMed ID list")
        count_text = search_result.get("count")
        total = int(count_text) if isinstance(count_text, str) and count_text.isdigit() else None
        summaries: list[JsonValue] = []
        note: dict[str, JsonValue] = {}
        source_urls = [search.url]
        if ids:
            read = await if_read(self._summaries(ids))
            if read:
                summaries, note, url = read
                source_urls.append(url)
            else:
                note = {"note": "The summaries could not be read just now. ids has every ID."}
        next_cursor = None
        if total is not None and options.offset + len(ids) < total:
            next_cursor = str(options.offset + options.limit)
        return AdapterResult(
            data={
                "query": options.query,
                "ids": ids,
                "summaries": summaries,
                "total": total,
                **note,
            },
            source_urls=source_urls,
            page=Page(next_cursor=next_cursor, total=total),
            attribution="U.S. National Library of Medicine",
        )

    async def _summaries(self, ids: list[str]) -> tuple[list[JsonValue], dict[str, JsonValue], str]:
        summary = await self._http.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi",
            allowed_hosts=("eutils.ncbi.nlm.nih.gov",),
            params={"db": "pubmed", "id": ",".join(ids), "retmode": "json"},
        )
        ensure_success(summary, provider=self.provider_id)
        payload = as_object(summary.json(), context="PubMed summary")
        result = as_object(payload.get("result"), context="PubMed summary result")
        rows = [result[pmid] for pmid in ids if pmid in result]
        note = unread_note(len(ids) - len(rows), len(ids), context="the PubMed summaries")
        return rows, note, summary.url

    async def _abstract(self, pmid: str) -> tuple[str, str]:
        result = await self._http.get(
            "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi",
            allowed_hosts=("eutils.ncbi.nlm.nih.gov",),
            params={"db": "pubmed", "id": pmid, "rettype": "abstract", "retmode": "text"},
        )
        ensure_success(result, provider=self.provider_id)
        # The abstract is plain text. A web page or a JSON message in its place is not one.
        if not result.text.strip() or result.text.lstrip()[0] in "<{":
            raise UpstreamError("PubMed sent no abstract")
        return result.text, result.url

    async def _get(self, options: PubMedGetOptions) -> AdapterResult:
        summary_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esummary.fcgi"
        abstract_url = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"
        summary, abstract = await asyncio.gather(
            self._http.get(
                summary_url,
                allowed_hosts=("eutils.ncbi.nlm.nih.gov",),
                params={"db": "pubmed", "id": options.pmid, "retmode": "json"},
            ),
            if_read(self._abstract(options.pmid)),
        )
        ensure_success(summary, provider=self.provider_id)
        summary_payload = as_object(summary.json(), context="PubMed summary")
        result = as_object(summary_payload.get("result"), context="PubMed summary result")
        record = result.get(options.pmid)
        if record is None:
            as_list(result.get("uids"), context="PubMed summary IDs")
            raise ResourceNotFound(f"PubMed record not found: {options.pmid}")
        text, abstract_source = abstract or (None, abstract_url)
        data: dict[str, JsonValue] = {"summary": record, "abstract": text}
        if abstract is None:
            data["note"] = "The abstract could not be read."
        return AdapterResult(
            data=data,
            source_urls=[summary.url, abstract_source],
            upstream_status=summary.status_code,
            attribution="U.S. National Library of Medicine",
        )


class EuropePMCAdapter(SourceAdapter):
    provider_id = "europepmc"

    def __init__(self, http: HttpGateway, *, timeout_seconds: float | None = None) -> None:
        self._http = http
        self._timeout_seconds = timeout_seconds
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Europe PMC",
            description="Search biomedical literature and retrieve open full-text records.",
            homepage="https://europepmc.org",
            license="Europe PMC terms; article licenses vary",
            attribution="Europe PMC / EMBL-EBI",
            capabilities=(
                CapabilityDescriptor(
                    id="articles.search",
                    summary="Search Europe PMC with cursor pagination.",
                    input_model=EuropePMCSearchOptions,
                ),
                CapabilityDescriptor(
                    id="articles.get",
                    summary="Get one Europe PMC record by source and external id.",
                    input_model=EuropePMCGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "articles.search":
            return await self._search(cast(EuropePMCSearchOptions, options))
        if capability_id == "articles.get":
            return await self._get(cast(EuropePMCGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query(
        self, query: str, limit: int, cursor: str, result_type: Literal["core", "lite"] = "core"
    ) -> AdapterResult:
        result = await self._http.get(
            "https://www.ebi.ac.uk/europepmc/webservices/rest/search",
            allowed_hosts=("www.ebi.ac.uk",),
            timeout_seconds=self._timeout_seconds,
            params={
                "query": query,
                "format": "json",
                "resultType": result_type,
                "pageSize": limit,
                "cursorMark": cursor,
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Europe PMC response")
        result_list = as_object(payload.get("resultList"), context="Europe PMC result list")
        records = as_list(result_list.get("result"), context="Europe PMC records")
        total = optional_int(payload.get("hitCount"))
        next_cursor = payload.get("nextCursorMark")
        return AdapterResult(
            data={"query": query, "records": records, "count": len(records), "total": total},
            source_urls=[result.url],
            page=Page(
                next_cursor=next_cursor if isinstance(next_cursor, str) else None,
                total=total,
            ),
            attribution="Europe PMC / EMBL-EBI",
        )

    async def _search(self, options: EuropePMCSearchOptions) -> AdapterResult:
        return await self._query(options.query, options.limit, options.cursor, options.result_type)

    async def _get(self, options: EuropePMCGetOptions) -> AdapterResult:
        result = await self._query(
            f"EXT_ID:{options.id} AND SRC:{options.source}",
            1,
            "*",
        )
        records = result.data.get("records") if isinstance(result.data, dict) else None
        if not isinstance(records, list) or not records:
            raise ResourceNotFound(f"Europe PMC record not found: {options.source}:{options.id}")
        result.data = {"record": records[0]}
        return result


class ArxivAdapter(SourceAdapter):
    provider_id = "arxiv"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="arXiv",
            description="Search arXiv e-prints and retrieve paper metadata through the Atom API.",
            homepage="https://arxiv.org",
            license="CC0 metadata; full-text licenses vary",
            attribution="arXiv",
            capabilities=(
                CapabilityDescriptor(
                    id="papers.search",
                    summary="Search arXiv papers through the public Atom API.",
                    input_model=ArxivSearchOptions,
                ),
                CapabilityDescriptor(
                    id="papers.get",
                    summary="Get one arXiv paper by identifier.",
                    input_model=ArxivGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "papers.search":
            search = cast(ArxivSearchOptions, options)
            return await self._query(
                search_query=search.query,
                limit=search.limit,
                start=search.start,
                sort_by=search.sort_by,
                sort_order=search.sort_order,
            )
        if capability_id == "papers.get":
            get = cast(ArxivGetOptions, options)
            arxiv_id = get.id.split("/abs/", 1)[-1]
            arxiv_id = re.sub(r"v\d+$", "", arxiv_id)
            result = await self._query(
                search_query=None,
                limit=1,
                start=0,
                sort_by="relevance",
                sort_order="descending",
                arxiv_id=arxiv_id,
            )
            entries = result.data.get("entries") if isinstance(result.data, dict) else None
            if not isinstance(entries, list) or not entries:
                raise ResourceNotFound(f"arXiv paper not found: {get.id}")
            result.data = {"paper": entries[0]}
            return result
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _query(
        self,
        *,
        search_query: str | None,
        limit: int,
        start: int,
        sort_by: str,
        sort_order: str,
        arxiv_id: str | None = None,
    ) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "start": start,
            "max_results": limit,
            "sortBy": sort_by,
            "sortOrder": sort_order,
        }
        if search_query is not None:
            params["search_query"] = search_query
        if arxiv_id is not None:
            params["id_list"] = arxiv_id
        result = await self._http.get(
            "https://export.arxiv.org/api/query",
            allowed_hosts=("export.arxiv.org",),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        try:
            root = SafeElementTree.fromstring(result.content)
        except (ParseError, ValueError, DefusedXmlException) as exc:
            raise UpstreamError("arXiv returned invalid Atom XML") from exc
        total_text = root.findtext("opensearch:totalResults", default="", namespaces=ATOM_NS)
        if root.tag != f"{{{ATOM_NS['atom']}}}feed" or not total_text.strip().isdigit():
            raise UpstreamError(
                "arXiv returned a page without a result count, so this is not evidence that "
                "nothing exists"
            )
        total = int(total_text)
        entries = [self._parse_entry(entry) for entry in root.findall("atom:entry", ATOM_NS)]
        if search_query is not None and not entries and start < total:
            raise UpstreamError(f"arXiv counts {total} papers but listed none. Try again")
        next_cursor = str(start + limit) if start + len(entries) < total else None
        return AdapterResult(
            data={
                "query": search_query,
                "entries": entries,
                "count": len(entries),
                "total": total,
            },
            source_urls=[result.url],
            page=Page(next_cursor=next_cursor, total=total),
            attribution="arXiv",
        )

    @staticmethod
    def _parse_entry(entry: Element) -> dict[str, JsonValue]:
        find = entry.find
        findall = entry.findall
        findtext = entry.findtext
        authors: list[JsonValue] = [
            author.findtext("atom:name", default="", namespaces=ATOM_NS)
            for author in findall("atom:author", ATOM_NS)
        ]
        links: list[JsonValue] = []
        for link in findall("atom:link", ATOM_NS):
            links.append(
                {
                    "href": link.attrib.get("href"),
                    "rel": link.attrib.get("rel"),
                    "type": link.attrib.get("type"),
                    "title": link.attrib.get("title"),
                }
            )
        categories: list[JsonValue] = [
            category.attrib.get("term") for category in findall("atom:category", ATOM_NS)
        ]
        primary = find("arxiv:primary_category", ATOM_NS)
        primary_term = primary.attrib.get("term") if primary is not None else None
        return {
            "id": findtext("atom:id", default="", namespaces=ATOM_NS),
            "title": " ".join(findtext("atom:title", default="", namespaces=ATOM_NS).split()),
            "summary": " ".join(findtext("atom:summary", default="", namespaces=ATOM_NS).split()),
            "published": findtext("atom:published", default="", namespaces=ATOM_NS),
            "updated": findtext("atom:updated", default="", namespaces=ATOM_NS),
            "authors": authors,
            "links": links,
            "categories": categories,
            "primary_category": primary_term,
            "doi": findtext("arxiv:doi", default=None, namespaces=ATOM_NS),
            "journal_ref": findtext("arxiv:journal_ref", default=None, namespaces=ATOM_NS),
            "comment": findtext("arxiv:comment", default=None, namespaces=ATOM_NS),
        }
