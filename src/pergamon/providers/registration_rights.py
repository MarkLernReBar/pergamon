"""Read European patent publications from the EPO linked open data register.

The EPO publishes bibliographic data for every EP publication as linked open data
under CC BY 4.0. One keyless SPARQL endpoint answers both capabilities. The data
carries no legal status, so a grant date is the only status evidence reported.
"""

from __future__ import annotations

import re
from typing import Final

from pydantic import (
    BaseModel,
    Field,
    JsonValue,
    ValidationError,
    field_validator,
)

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, primitive_id
from pergamon.primitives import Document
from pergamon.providers.base import SourceAdapter

_HOST = "data.epo.org"
_ENDPOINT = f"https://{_HOST}/linked-data/query"
_RECORD_URL = f"https://{_HOST}/linked-data/data/publication/EP/{{number}}/{{kind}}"
_TERMS_URL = "https://www.epo.org/en/searching-for-patents/data/linked-open-data"
_PUB_URI = "http://data.epo.org/linked-data/data/publication/EP/{number}/{kind}/-"
_KINDS: Final = ("A1", "A2", "A3", "A4", "A8", "A9", "B1", "B2", "B3", "B8", "B9")
_PAGE_SIZE = 25
_CITED_CAP = 25
_SEP = "\u001f"
_PUBLICATION = re.compile(r"^EP ?([0-9]{1,7})(?: ?([AB][1-9]))?$")

STATUS_NOTE = (
    "The EPO linked data holds bibliographic data only. 'granted' means the application has a "
    "recorded grant date. 'status_unavailable' does not mean refused, withdrawn or lapsed: "
    "opposition, lapse, renewal and ownership transfer are not in this data."
)
LIMITATIONS = (
    "EP publications only, not national patents, trademarks or designs. Applicants are the names "
    "printed on the publication, not the current owner. EPO states the data is not an official "
    "publication and that the endpoint is for occasional use, not a production backend."
)

_PREFIXES = (
    "PREFIX p: <http://data.epo.org/linked-data/def/patent/>\n"
    "PREFIX vc: <http://www.w3.org/2006/vcard/ns#>\n"
    "PREFIX rdfs: <http://www.w3.org/2000/01/rdf-schema#>\n"
)


class PatentPublicationOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    publication: str = Field(
        min_length=3,
        max_length=14,
        description=(
            "EP publication number, with or without a kind code, for example EP1000000 or "
            "EP 1000000 B1. Without a kind code every published kind is returned."
        ),
    )

    @field_validator("publication", mode="after")
    @classmethod
    def _shape(cls, value: str) -> str:
        match = _PUBLICATION.fullmatch(value.upper())
        if not match:
            raise ValueError("Use an EP publication number such as EP1000000 or EP 1000000 B1")
        number, kind = match.groups()
        return f"EP{number.zfill(7)}{kind or ''}"


class PatentApplicantOptions(BaseModel, extra="forbid", str_strip_whitespace=True):
    applicant: str = Field(
        min_length=3,
        max_length=200,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description=(
            "Applicant name exactly as printed on EP publications. Matches the name as typed and "
            "in upper case. It is not a fuzzy or substring search."
        ),
    )
    page: int = Field(default=1, ge=1, le=400)


class _Cell(BaseModel, strict=True):
    value: str


class _Row(BaseModel):
    pub: str
    label: str
    kind: str
    date: str
    app: str | None = None
    filing: str | None = None
    grant: str | None = None
    titles: str = ""
    applicants: str = ""
    inventors: str = ""
    cited: str | None = None


class _Results(BaseModel, strict=True):
    bindings: list[dict[str, _Cell]]


class _Response(BaseModel, strict=True):
    results: _Results


def _literal(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _select(anchor: str, tail: str, *, cited: bool) -> str:
    cited_select = (
        f'  (GROUP_CONCAT(DISTINCT STR(?cites); separator="{_SEP}") AS ?cited)\n' if cited else ""
    )
    cited_match = "  OPTIONAL { ?pub p:citesPatentPublication ?cites }\n" if cited else ""
    return (
        f"{_PREFIXES}SELECT ?pub ?label ?kind ?date ?app ?filing ?grant\n"
        '  (GROUP_CONCAT(DISTINCT CONCAT(LANG(?t), "|", STR(?t));'
        f' separator="{_SEP}") AS ?titles)\n'
        f'  (GROUP_CONCAT(DISTINCT ?an; separator="{_SEP}") AS ?applicants)\n'
        f'  (GROUP_CONCAT(DISTINCT ?in; separator="{_SEP}") AS ?inventors)\n'
        f"{cited_select}"
        "WHERE {\n"
        f"  {anchor}\n"
        "  ?pub rdfs:label ?label ; p:publicationKind ?kindUri ; p:publicationDate ?date .\n"
        '  BIND(REPLACE(STR(?kindUri), "^.*publicationKind_", "") AS ?kind)\n'
        "  OPTIONAL { ?pub p:titleOfInvention ?t }\n"
        "  OPTIONAL { ?pub p:applicantVC/vc:fn ?an }\n"
        "  OPTIONAL { ?pub p:inventorVC/vc:fn ?in }\n"
        f"{cited_match}"
        "  OPTIONAL { ?pub p:application ?app .\n"
        "    OPTIONAL { ?app p:filingDate ?filing } OPTIONAL { ?app p:grantDate ?grant } }\n"
        "}\n"
        f"GROUP BY ?pub ?label ?kind ?date ?app ?filing ?grant\n{tail}"
    )


def _cited_label(uri: str) -> str | None:
    match = re.search(r"/publication/([A-Z]{2})/([^/]+)/([^/]+)/-$", uri)
    return " ".join(match.groups()) if match else None


def _split(publication: str) -> tuple[str, str | None]:
    match = _PUBLICATION.fullmatch(publication)
    if not match:
        raise ValueError("Not an EP publication number")
    number, kind = match.groups()
    return number, kind


def _record(row: _Row) -> dict[str, JsonValue]:
    match = re.fullmatch(r"EP ([0-9]{7}) (.+)", row.label)
    if not match:
        raise UpstreamError("Unexpected EP publication label from the EPO register")
    number, kind = match.groups()
    titles: dict[str, str] = {}
    for part in filter(None, row.titles.split(_SEP)):
        lang, _, text = part.partition("|")
        if text:
            titles.setdefault(lang or "und", text)
    title = titles.get("en") or next(iter(titles.values()), None)
    cited: list[JsonValue] = [
        label for uri in filter(None, (row.cited or "").split(_SEP)) if (label := _cited_label(uri))
    ]
    application = row.app.rsplit("/", 1)[-1] if row.app else None
    return {
        "id": f"EP{number}{kind}",
        "citation": row.label,
        "title": title,
        "titles": dict(titles),
        "applicants": [name for name in row.applicants.split(_SEP) if name],
        "inventors": [name for name in row.inventors.split(_SEP) if name],
        "publication_kind": kind,
        "publication_date": row.date,
        "filing_date": row.filing,
        "grant_date": row.grant,
        "application_number": f"EP{application}" if application else None,
        "status": "granted" if row.grant else "status_unavailable",
        "cited_publication_count": len(cited) if row.cited is not None else None,
        "cited_publications": cited[:_CITED_CAP],
        "url": _RECORD_URL.format(number=number, kind=kind),
    }


def _text(record: dict[str, JsonValue], key: str) -> str | None:
    value = record.get(key)
    return value if isinstance(value, str) else None


def _names(record: dict[str, JsonValue], key: str) -> list[str]:
    value = record.get(key)
    return [name for name in value if isinstance(name, str)] if isinstance(value, list) else []


def _primitive(provider: str, record: dict[str, JsonValue]) -> Document:
    identifiers = {"epo_publication": _text(record, "id") or ""}
    application = _text(record, "application_number")
    if application:
        identifiers["epo_application"] = application
    return Document(
        id=primitive_id(provider, record["id"]),
        provider=provider,
        title=_text(record, "title") or _text(record, "citation") or "EP patent publication",
        url=_text(record, "url"),
        identifiers=identifiers,
        document_type="patent_publication",
        authors=_names(record, "inventors"),
        published_at=parse_datetime(_text(record, "publication_date")),
        attributes={
            key: record[key]
            for key in ("applicants", "status", "filing_date", "grant_date", "citation")
        },
    )


class EpoPatentRegister(SourceAdapter):
    provider_id = "epo-patents"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"patents.get", "patents.by_applicant"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="EPO linked open data (EP patent publications)",
            description=(
                "European patent publications from the EPO linked open data register: citation, "
                "title, applicants, inventors, filing, publication and grant dates and cited "
                "publications. No legal status is published, so status is limited to whether a "
                "grant date is recorded."
            ),
            homepage=_TERMS_URL,
            license="CC BY 4.0, fair use policy. " + _TERMS_URL,
            attribution=(
                "Contains data from the European Patent Office linked open EP data, "
                "licensed CC BY 4.0. Not an official EPO publication."
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="patents.get",
                    summary=(
                        "Read one EP patent publication by number, such as EP1000000 or "
                        "EP 1000000 B1. Returns title, applicants, dates, grant evidence and "
                        "cited publications."
                    ),
                    input_model=PatentPublicationOptions,
                ),
                CapabilityDescriptor(
                    id="patents.by_applicant",
                    summary=(
                        "List EP publications for an applicant name written exactly as printed "
                        f"on the publication. Newest first, {_PAGE_SIZE} per page."
                    ),
                    input_model=PatentApplicantOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        try:
            if capability_id == "patents.get" and isinstance(options, PatentPublicationOptions):
                return await self._get(options)
            if capability_id == "patents.by_applicant" and isinstance(
                options, PatentApplicantOptions
            ):
                return await self._by_applicant(options)
        except ValidationError:
            raise UpstreamError("Invalid EPO linked data response") from None
        raise UpstreamError(f"Unsupported EPO patent request: {capability_id}")

    async def _select(self, query: str) -> tuple[list[_Row], str]:
        result = await self._http.get(
            _ENDPOINT,
            allowed_hosts=(_HOST,),
            params={"query": query},
            headers={"Accept": "application/sparql-results+json"},
            timeout_seconds=40.0,
        )
        ensure_success(result, provider=self.provider_id)
        payload = _Response.model_validate(result.json())
        rows = [
            _Row.model_validate({name: cell.value for name, cell in binding.items()})
            for binding in payload.results.bindings
        ]
        return rows, result.url

    async def _get(self, options: PatentPublicationOptions) -> AdapterResult:
        number, kind = _split(options.publication)
        kinds = (kind,) if kind else _KINDS
        values = " ".join(f"<{_PUB_URI.format(number=number, kind=k)}>" for k in kinds)
        rows, url = await self._select(
            _select(f"VALUES ?pub {{ {values} }}", "ORDER BY ?date ?kind", cited=True)
        )
        if not rows:
            raise ResourceNotFound(
                f"EP publication not found in the EPO register: {options.publication}"
            )
        records = [_record(row) for row in rows]
        if any(str(r["id"])[2:9] != number for r in records):
            raise UpstreamError("EPO register returned a different publication than requested")
        return AdapterResult(
            data={
                "publication": f"EP{number}",
                "records": records,
                "count": len(records),
                "status_note": STATUS_NOTE,
                "limitations": LIMITATIONS,
                "terms_url": _TERMS_URL,
            },
            source_urls=[url],
            primitives=[_primitive(self.provider_id, r) for r in records],
        )

    async def _by_applicant(self, options: PatentApplicantOptions) -> AdapterResult:
        names = dict.fromkeys((options.applicant, options.applicant.upper()))
        values = " ".join(_literal(name) for name in names)
        offset = (options.page - 1) * _PAGE_SIZE
        anchor = f"?vcx vc:fn ?name . VALUES ?name {{ {values} }} ?pub p:applicantVC ?vcx ."
        tail = f"ORDER BY DESC(?date) ?pub LIMIT {_PAGE_SIZE + 1} OFFSET {offset}"
        rows, url = await self._select(_select(anchor, tail, cited=False))
        records = [_record(row) for row in rows]
        more = len(records) > _PAGE_SIZE
        records = records[:_PAGE_SIZE]
        return AdapterResult(
            data={
                "applicant": options.applicant,
                "records": records,
                "count": len(records),
                "status_note": STATUS_NOTE,
                "terms_url": _TERMS_URL,
                "limitations": (
                    "Exact applicant name only; an empty page can mean a different spelling. "
                    + LIMITATIONS
                ),
            },
            source_urls=[url],
            page=Page(next_cursor=str(options.page + 1) if more else None),
            primitives=[_primitive(self.provider_id, r) for r in records],
        )
