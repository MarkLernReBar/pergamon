"""United States Reports (official US Supreme Court reporter) from Harvard's Caselaw Access Project.

CAP publishes one static folder per volume at ``static.case.law/us/<volume>/``:
``VolumeMetadata.json``, ``CasesMetadata.json`` (every case in the volume), ``cases/<file>.json``
(metadata plus the OCR text of each opinion), ``html/<file>.html`` and ``case-pdfs/<file>.pdf``.
A case file ID is the zero-padded opening page and a two-digit sequence, such as ``0483-01``.

What the source does and does not record:
- A volume holds many cases that open on the same page (orders lists, memorandum dispositions).
  A lookup by opening page returns every one of them and never picks one.
- Early volumes (the Dallas-era volumes 1 to 4) also hold state and lower-court decisions, and some
  later volumes hold other courts. Each case states its court and the search keeps other courts out
  unless asked.
- Decision dates are published as written: a year, a year and month or a full date.
- Case text is raw OCR that has not been human-checked. Headnotes are redacted in volumes that are
  not yet public domain (``redacted`` on the volume).
- The archive stops at the volumes CAP digitized. It is a historical archive, not current law,
  and nothing here is legal advice.
- A few late volumes have a ``CasesMetadata.json`` larger than the gateway response limit. A search
  by opening page then falls back to the volume's file listing, which gives file IDs only.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from typing import Literal, cast

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import primitive_id, text_value
from pergamon.primitives import Document, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, unread_note

CAP_HOSTS = ("static.case.law",)
STATIC_ROOT = "https://static.case.law/us"
SUPREME_COURT = "Supreme Court of the United States"

DatePrecision = Literal["year", "month", "day"]

_FILE_ID = r"[0-9]{4}-[0-9]{2}"
_FILE_ID_IN_LISTING = re.compile(rf"/cases/({_FILE_ID})\.json")
_DATE = re.compile(r"^(?P<y>[0-9]{4})(?:-(?P<m>[0-9]{2})(?:-(?P<d>[0-9]{2}))?)?$")
_TOKEN = re.compile(r"[a-z0-9]+")


class _Options(BaseModel):
    model_config = ConfigDict(extra="forbid")


class CaseSearchOptions(_Options):
    volume: int = Field(
        ge=1,
        le=999,
        description="US Reports volume, the first number of a citation such as 347 U.S. 483.",
    )
    name: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        pattern=r"^[A-Za-z0-9][A-Za-z0-9 &'.,-]*$",
        description="Words from the case name. Every word must start a word of the case name.",
    )
    first_page: int | None = Field(
        default=None,
        ge=1,
        le=9999,
        description="Official opening page, the last number of a citation such as 347 U.S. 483.",
    )
    include_other_courts: bool = Field(
        default=False,
        description=(
            "Also return cases decided by courts other than the Supreme Court of the "
            "United States, which early volumes reproduce."
        ),
    )
    limit: int = Field(default=20, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=5000)

    @model_validator(mode="after")
    def _needs_a_criterion(self) -> CaseSearchOptions:
        if self.name is None and self.first_page is None:
            raise ValueError("Give a case name, an opening page or both")
        return self


class CaseGetOptions(_Options):
    volume: int = Field(ge=1, le=999)
    case_file_id: str = Field(
        pattern=rf"^{_FILE_ID}$",
        description="Case file ID from cases.search, such as 0483-01 (opening page, sequence).",
    )
    excerpt_chars: int = Field(
        default=2000,
        ge=0,
        le=20_000,
        description="Characters of OCR text to return from the start of each opinion. 0 for none.",
    )


class UsReportsVolume(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: int
    publication_year: int | None
    start_year: int | None
    end_year: int | None
    publisher: str | None
    nominative_reporter: str | None
    headnotes_redacted: bool | None
    volume_url: str
    metadata_url: str


class CitationRef(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: str
    cite: str


class UsReportsCase(BaseModel):
    """One case as the volume's metadata states it."""

    model_config = ConfigDict(extra="forbid")

    volume: int
    case_file_id: str
    cap_case_id: int
    name: str
    name_abbreviation: str | None
    decision_date: str | None
    decision_date_precision: DatePrecision | None
    docket_number: str | None
    first_page: str
    last_page: str | None
    official_citation: str | None
    official_citation_matches_opening_page: bool
    citations: list[CitationRef]
    court: str
    is_us_supreme_court: bool
    same_opening_page_count: int | None = Field(
        description="Cases opening here, including this one. Unknown on single-file reads."
    )
    word_count: int | None
    ocr_confidence: float | None
    case_url: str
    html_url: str
    pdf_url: str


class CaseFileRef(BaseModel):
    """A case file known only from the volume listing, with no metadata read."""

    model_config = ConfigDict(extra="forbid")

    volume: int
    case_file_id: str
    first_page: str
    case_url: str
    html_url: str
    pdf_url: str


class CaseSearchData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: UsReportsVolume
    name: str | None
    first_page: int | None
    include_other_courts: bool
    cases: list[UsReportsCase]
    file_ids_only: list[CaseFileRef]
    count: int
    total_matching: int
    excluded_other_court_cases: int
    ambiguous: bool = Field(
        description="True when more than one case matched. Choose by case_file_id, not by order."
    )
    metadata_available: bool
    notes: list[str]


class OpinionExcerpt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    index: int
    type: str | None
    author: str | None
    text_chars: int
    excerpt: str
    truncated: bool


class CaseDetail(UsReportsCase):
    parties: list[str]
    judges: list[str]
    opinions_total: int
    opinions: list[OpinionExcerpt]
    opinions_omitted: int
    cites_to_count: int
    source_last_updated: str | None
    source_batch: str | None
    source_sha256: str | None


class CaseGetData(BaseModel):
    model_config = ConfigDict(extra="forbid")

    volume: UsReportsVolume
    case: CaseDetail
    notes: list[str]


NOTES: list[str] = [
    "United States Reports through the volumes Harvard digitized. This is a historical archive, "
    "not current law, and not legal advice. Later history of a case is not recorded here.",
    "Case text is raw OCR that has not been human-checked. Names, dates, docket numbers and "
    "citations were reviewed by Harvard, so check quotations against the printed report.",
    "Decision dates are as published: a year, a year and month, or a full date.",
    "Several cases can open on the same page. Choose by case_file_id.",
]

_MAX_OPINIONS = 8
_SEARCH_TTL = 604_800
_GET_TTL = 604_800


def _volume_url(volume: int) -> str:
    return f"{STATIC_ROOT}/{volume}/"


def _case_urls(volume: int, file_id: str) -> tuple[str, str, str]:
    base = f"{STATIC_ROOT}/{volume}"
    return (
        f"{base}/cases/{file_id}.json",
        f"{base}/html/{file_id}.html",
        f"{base}/case-pdfs/{file_id}.pdf",
    )


def _cite_key(cite: str) -> str:
    return re.sub(r"[^a-z0-9]", "", cite.lower())


def _tokens(text: str) -> list[str]:
    return _TOKEN.findall(text.lower())


def _name_matches(query_tokens: list[str], *names: str | None) -> bool:
    words = [word for name in names if name for word in _tokens(name)]
    return all(any(word.startswith(token) for word in words) for token in query_tokens)


def _int(value: JsonValue | None) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value


def _date(value: JsonValue | None) -> tuple[str | None, DatePrecision | None]:
    text = text_value(value)
    if text is None:
        return None, None
    match = _DATE.match(text)
    if match is None:
        return text, None
    if match["d"]:
        return text, "day"
    return text, ("month" if match["m"] else "year")


def parse_volume(volume: int, payload: JsonValue) -> UsReportsVolume:
    """Read VolumeMetadata.json and confirm it describes the volume that was asked for."""
    doc = as_object(payload, context="CAP volume metadata")
    if text_value(doc.get("volume_number")) != str(volume):
        raise UpstreamError(f"CAP returned metadata for a different volume than {volume}")
    jurisdictions = doc.get("jurisdictions")
    if isinstance(jurisdictions, list) and not any(
        isinstance(item, dict) and item.get("name") == "U.S." for item in jurisdictions
    ):
        raise UpstreamError(f"CAP volume {volume} is not a United States Reports volume")
    nominative = doc.get("nominative_reporter")
    redacted = doc.get("redacted")
    return UsReportsVolume(
        volume=volume,
        publication_year=_int(doc.get("publication_year")),
        start_year=_int(doc.get("start_year")),
        end_year=_int(doc.get("end_year")),
        publisher=text_value(doc.get("publisher")),
        nominative_reporter=(
            text_value(nominative.get("short_name")) if isinstance(nominative, dict) else None
        ),
        headnotes_redacted=redacted if isinstance(redacted, bool) else None,
        volume_url=_volume_url(volume),
        metadata_url=f"{STATIC_ROOT}/{volume}/VolumeMetadata.json",
    )


def parse_case(
    volume: int,
    doc: dict[str, JsonValue],
    *,
    same_page_count: int | None = None,
) -> UsReportsCase:
    """Normalize one CAP case record. Rejects a record that does not belong to this volume."""
    file_id = text_value(doc.get("file_name"))
    first_page = text_value(doc.get("first_page"))
    cap_id = _int(doc.get("id"))
    name = text_value(doc.get("name"))
    if file_id is None or re.fullmatch(_FILE_ID, file_id) is None:
        raise UpstreamError("CAP case record has no valid file_name")
    if first_page is None or not first_page.isdigit() or int(first_page) != int(file_id[:4]):
        raise UpstreamError(f"CAP case {file_id} opening page does not match its file name")
    if cap_id is None or name is None:
        raise UpstreamError(f"CAP case {file_id} has no id or name")
    court = as_object(doc.get("court"), context="CAP court")
    court_name = text_value(court.get("name"))
    if court_name is None:
        raise UpstreamError(f"CAP case {file_id} has no court")
    citations: list[CitationRef] = []
    for item in as_list(doc.get("citations") or [], context="CAP citations"):
        entry = as_object(item, context="CAP citation")
        kind, cite = text_value(entry.get("type")), text_value(entry.get("cite"))
        if kind and cite:
            citations.append(CitationRef(type=kind, cite=cite))
    official = next((c.cite for c in citations if c.type == "official"), None)
    expected = f"{volume} U.S. {int(first_page)}"
    decision_date, precision = _date(doc.get("decision_date"))
    analysis = doc.get("analysis")
    analysis = analysis if isinstance(analysis, dict) else {}
    confidence = analysis.get("ocr_confidence")
    case_url, html_url, pdf_url = _case_urls(volume, file_id)
    return UsReportsCase(
        volume=volume,
        case_file_id=file_id,
        cap_case_id=cap_id,
        name=name,
        name_abbreviation=text_value(doc.get("name_abbreviation")),
        decision_date=decision_date,
        decision_date_precision=precision,
        docket_number=text_value(doc.get("docket_number")),
        first_page=first_page,
        last_page=text_value(doc.get("last_page")),
        official_citation=official,
        official_citation_matches_opening_page=(
            official is not None and _cite_key(official) == _cite_key(expected)
        ),
        citations=citations,
        court=court_name,
        is_us_supreme_court=court_name == SUPREME_COURT,
        same_opening_page_count=same_page_count,
        word_count=_int(analysis.get("word_count")),
        ocr_confidence=(
            float(confidence)
            if isinstance(confidence, (int, float)) and not isinstance(confidence, bool)
            else None
        ),
        case_url=case_url,
        html_url=html_url,
        pdf_url=pdf_url,
    )


def _published_at(case: UsReportsCase) -> datetime | None:
    if case.decision_date_precision != "day" or case.decision_date is None:
        return None
    try:
        return datetime.fromisoformat(case.decision_date).replace(tzinfo=UTC)
    except ValueError:
        return None


def _document(case: UsReportsCase, *, content: str | None = None) -> Document:
    identifiers = {
        "cap_case_id": str(case.cap_case_id),
        "case_file": f"us/{case.volume}/{case.case_file_id}",
    }
    if case.official_citation:
        identifiers["official_citation"] = case.official_citation
    attributes = case.model_dump(
        mode="json",
        include={
            "decision_date",
            "decision_date_precision",
            "volume",
            "first_page",
            "case_file_id",
            "official_citation",
            "docket_number",
            "court",
            "is_us_supreme_court",
            "official_citation_matches_opening_page",
            "same_opening_page_count",
            "html_url",
            "pdf_url",
        },
    )
    return Document(
        id=primitive_id("us-reports", case.volume, case.case_file_id),
        provider="us-reports",
        title=case.name_abbreviation or case.name,
        summary=case.official_citation,
        url=case.html_url,
        document_type="court_opinion",
        identifiers=identifiers,
        labels=[case.court],
        published_at=_published_at(case),
        attributes=cast(dict[str, JsonValue], attributes),
        content=content,
    )


def _text_list(value: JsonValue | None) -> list[str]:
    if not isinstance(value, list):
        return []
    return [text for item in value if (text := text_value(item)) is not None]


def _opinions(body: dict[str, JsonValue], excerpt_chars: int) -> tuple[int, list[OpinionExcerpt]]:
    items = as_list(body.get("opinions"), context="CAP opinions")
    opinions: list[OpinionExcerpt] = []
    for index, item in enumerate(items):
        if not isinstance(item, dict) or index >= _MAX_OPINIONS:
            continue
        text = item.get("text")
        text = text if isinstance(text, str) else ""
        opinions.append(
            OpinionExcerpt(
                index=index,
                type=text_value(item.get("type")),
                author=text_value(item.get("author")),
                text_chars=len(text),
                excerpt=text[:excerpt_chars],
                truncated=len(text) > excerpt_chars,
            )
        )
    return len(items), opinions


class USReportsAdapter(SourceAdapter):
    provider_id = "us-reports"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"cases.search", "cases.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Reports (Caselaw Access Project)",
            description=(
                "Find a case inside one volume of the United States Reports by words from its "
                "name or by its official opening page, then read it by case file ID to check "
                "the citation, exact case name, decision date, court and OCR opinion text. "
                "A historical archive digitized by Harvard Law School Library, not current law "
                "and not legal advice. Several cases can share an opening page, so search "
                "returns every one and never chooses."
            ),
            homepage="https://case.law/",
            license=(
                "Caselaw Access Project data and metadata are released by the President and "
                "Fellows of Harvard College under CC0 1.0 Universal (see "
                "https://case.law/terms/). The text is raw OCR provided as is, without warranty."
            ),
            attribution=(
                "Caselaw Access Project, Harvard Law School Library Innovation Lab "
                "(https://case.law/). Harvard asks that the project be credited and that "
                "improvements stay freely available."
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="cases.search",
                    summary=(
                        "Find cases in one US Reports volume by case-name words or official "
                        "opening page, with every same-page case and its case file ID."
                    ),
                    input_model=CaseSearchOptions,
                ),
                CapabilityDescriptor(
                    id="cases.get",
                    summary=(
                        "Read one US Reports case by volume and case file ID: citation, exact "
                        "name, decision date, court, source document links and opinion excerpts."
                    ),
                    input_model=CaseGetOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "cases.search":
            return await self._search(cast(CaseSearchOptions, options))
        if capability_id == "cases.get":
            return await self._get(cast(CaseGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _volume(self, volume: int) -> tuple[UsReportsVolume, str]:
        url = f"{STATIC_ROOT}/{volume}/VolumeMetadata.json"
        result = await self._http.get(url, allowed_hosts=CAP_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"No US Reports volume {volume} in the Caselaw Access Project")
        ensure_success(result, provider=self.provider_id)
        return parse_volume(volume, result.json()), result.url

    async def _search(self, options: CaseSearchOptions) -> AdapterResult:
        volume, volume_source = await self._volume(options.volume)
        metadata_url = f"{STATIC_ROOT}/{options.volume}/CasesMetadata.json"
        try:
            result = await self._http.get(metadata_url, allowed_hosts=CAP_HOSTS)
        except UpstreamResponseTooLarge as exc:
            return await self._search_listing(options, volume, volume_source, exc)
        if result.status_code == 404:
            raise ResourceNotFound(f"US Reports volume {options.volume} has no case metadata")
        ensure_success(result, provider=self.provider_id)
        records = [
            as_object(item, context="CAP case metadata")
            for item in as_list(result.json(), context="CAP volume case list")
        ]
        unread = sum(
            not text_value(record.get("name")) or not text_value(record.get("first_page"))
            for record in records
        )
        skipped = unread_note(unread, len(records), context="the CAP case list")
        if not records:
            raise UpstreamError(
                f"CAP lists no cases at all for volume {options.volume}, so this is not evidence "
                "that the case does not exist"
            )
        page_counts: dict[str, int] = {}
        for record in records:
            page = text_value(record.get("first_page")) or ""
            page_counts[page] = page_counts.get(page, 0) + 1
        query_tokens = _tokens(options.name) if options.name else []
        wanted_page = str(options.first_page) if options.first_page is not None else None
        matches: list[UsReportsCase] = []
        other_courts = 0
        for record in records:
            page = text_value(record.get("first_page")) or ""
            if wanted_page is not None and page != wanted_page:
                continue
            if query_tokens and not _name_matches(
                query_tokens,
                text_value(record.get("name")),
                text_value(record.get("name_abbreviation")),
            ):
                continue
            case = parse_case(options.volume, record, same_page_count=page_counts[page])
            if not case.is_us_supreme_court and not options.include_other_courts:
                other_courts += 1
                continue
            matches.append(case)
        window = matches[options.offset : options.offset + options.limit]
        has_more = options.offset + options.limit < len(matches)
        notes = list(NOTES)
        if skipped:
            notes.append(str(skipped["note"]))
        if len(matches) > 1:
            notes.append(
                f"{len(matches)} cases matched. Do not assume the first is the one you cited."
            )
        if other_courts:
            notes.append(
                f"{other_courts} matching case(s) from other courts were left out. Set "
                "include_other_courts to see them."
            )
        if not matches and wanted_page is not None:
            notes.append(
                f"No case opens on page {wanted_page} of volume {options.volume}. A page inside "
                "a case is not an opening page, so a pin-cite page will not match."
            )
        data = CaseSearchData(
            volume=volume,
            name=options.name,
            first_page=options.first_page,
            include_other_courts=options.include_other_courts,
            cases=window,
            file_ids_only=[],
            count=len(window),
            total_matching=len(matches),
            excluded_other_court_cases=other_courts,
            ambiguous=len(matches) > 1,
            metadata_available=True,
            notes=notes,
        )
        primitives: list[Primitive] = [_document(case) for case in window]
        return AdapterResult(
            data=cast(JsonValue, data.model_dump(mode="json")),
            source_urls=[volume_source, result.url],
            page=Page(
                next_cursor=str(options.offset + options.limit) if has_more else None,
                total=len(matches),
            ),
            primitives=primitives,
            cache_ttl_seconds=_SEARCH_TTL,
        )

    async def _search_listing(
        self,
        options: CaseSearchOptions,
        volume: UsReportsVolume,
        volume_source: str,
        too_large: UpstreamResponseTooLarge,
    ) -> AdapterResult:
        if options.first_page is None or options.name is not None:
            raise UpstreamResponseTooLarge(
                f"US Reports volume {options.volume} has a case metadata file larger than the "
                "gateway response limit, so it cannot be searched by name. Search it by "
                "first_page alone, or call cases.get with a case file ID."
            ) from too_large
        listing_url = f"{STATIC_ROOT}/{options.volume}/cases/"
        result = await self._http.get(listing_url, allowed_hosts=CAP_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(f"US Reports volume {options.volume} has no case files")
        ensure_success(result, provider=self.provider_id)
        prefix = f"{options.first_page:04d}-"
        listed = set(_FILE_ID_IN_LISTING.findall(result.text))
        if not listed:
            raise UpstreamError(
                f"CAP listed no case files that could be read for volume {options.volume}, so this "
                "is not evidence that the case does not exist"
            )
        file_ids = sorted(fid for fid in listed if fid.startswith(prefix))
        refs: list[CaseFileRef] = []
        for file_id in file_ids:
            case_url, html_url, pdf_url = _case_urls(options.volume, file_id)
            refs.append(
                CaseFileRef(
                    volume=options.volume,
                    case_file_id=file_id,
                    first_page=str(options.first_page),
                    case_url=case_url,
                    html_url=html_url,
                    pdf_url=pdf_url,
                )
            )
        window = refs[options.offset : options.offset + options.limit]
        notes = [
            *NOTES,
            "This volume's metadata file is larger than the gateway response limit, so only the "
            "file listing was read. Names, courts and citations are not verified here. Call "
            "cases.get for each case file ID before relying on it.",
        ]
        if len(refs) > 1:
            notes.append(f"{len(refs)} case files open on this page. Check each one.")
        data = CaseSearchData(
            volume=volume,
            name=None,
            first_page=options.first_page,
            include_other_courts=options.include_other_courts,
            cases=[],
            file_ids_only=window,
            count=len(window),
            total_matching=len(refs),
            excluded_other_court_cases=0,
            ambiguous=len(refs) > 1,
            metadata_available=False,
            notes=notes,
        )
        has_more = options.offset + options.limit < len(refs)
        return AdapterResult(
            data=cast(JsonValue, data.model_dump(mode="json")),
            source_urls=[volume_source, result.url],
            primitives=[
                Document(
                    id=primitive_id("us-reports", ref.volume, ref.case_file_id),
                    provider="us-reports",
                    title=f"US Reports volume {ref.volume}, unverified file {ref.case_file_id}",
                    url=ref.case_url,
                    document_type="case_file_reference",
                    identifiers={"case_file": f"us/{ref.volume}/{ref.case_file_id}"},
                    attributes={
                        "case_file_id": ref.case_file_id, "volume": ref.volume,
                        "first_page": ref.first_page, "metadata_available": False,
                    },
                )
                for ref in window
            ],
            page=Page(
                next_cursor=str(options.offset + options.limit) if has_more else None,
                total=len(refs),
            ),
            cache_ttl_seconds=_SEARCH_TTL,
        )

    async def _get(self, options: CaseGetOptions) -> AdapterResult:
        volume, volume_source = await self._volume(options.volume)
        case_url, _, _ = _case_urls(options.volume, options.case_file_id)
        result = await self._http.get(case_url, allowed_hosts=CAP_HOSTS)
        if result.status_code == 404:
            raise ResourceNotFound(
                f"US Reports {options.volume} has no case file {options.case_file_id}"
            )
        ensure_success(result, provider=self.provider_id)
        doc = as_object(result.json(), context="CAP case file")
        base = parse_case(options.volume, doc)
        if base.case_file_id != options.case_file_id:
            raise UpstreamError(
                f"CAP returned case file {base.case_file_id} for the request {options.case_file_id}"
            )
        body = as_object(doc.get("casebody"), context="CAP case body")
        total, opinions = _opinions(body, options.excerpt_chars)
        provenance = doc.get("provenance")
        provenance = provenance if isinstance(provenance, dict) else {}
        analysis = doc.get("analysis")
        analysis = analysis if isinstance(analysis, dict) else {}
        cites_to = doc.get("cites_to")
        detail = CaseDetail(
            **base.model_dump(),
            parties=_text_list(body.get("parties")),
            judges=_text_list(body.get("judges")),
            opinions_total=total,
            opinions=opinions,
            opinions_omitted=total - len(opinions),
            cites_to_count=len(cites_to) if isinstance(cites_to, list) else 0,
            source_last_updated=text_value(doc.get("last_updated")),
            source_batch=text_value(provenance.get("batch")),
            source_sha256=text_value(analysis.get("sha256")),
        )
        notes = list(NOTES)
        if not detail.is_us_supreme_court:
            notes.append(f"This case was decided by {detail.court}, not the US Supreme Court.")
        if not detail.official_citation_matches_opening_page:
            notes.append(
                "The official citation in the source does not match this volume and opening "
                f"page ({detail.official_citation or 'none given'}). Verify against the report."
            )
        if volume.headnotes_redacted:
            notes.append("This volume's headnotes are redacted by the publisher.")
        if detail.opinions_omitted:
            notes.append(f"{detail.opinions_omitted} further opinion(s) not shown.")
        data = CaseGetData(volume=volume, case=detail, notes=notes)
        first_text = opinions[0].excerpt if opinions and opinions[0].excerpt else None
        return AdapterResult(
            data=cast(JsonValue, data.model_dump(mode="json")),
            source_urls=[volume_source, result.url],
            primitives=[_document(detail, content=first_text)],
            cache_ttl_seconds=_GET_TTL,
        )
