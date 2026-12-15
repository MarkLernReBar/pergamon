"""Cited reading of published E-rate Form 470 attachments on USAC publicdata.

Reads one document at a grounded ``publicdata.usac.org/EPC/Prd/Form470/`` URL and
returns verbatim, located excerpts: PDF pages, spreadsheet cells and Word
paragraphs. Every citation carries the fetch timestamp and the SHA-256 digest of
the exact bytes read, so an answer can be checked against the published file.

Grounded scope only. The URL must be HTTPS on the USAC publicdata host under the
numeric Form 470 path, and the gateway refuses any redirect off that host. Only
text is read: macros and formulas are never executed (spreadsheets open with
cached values only) and no OCR is performed - a document without extractable
text reports that honestly instead of inventing content.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib
import io
import zipfile
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Literal, Protocol, cast
from urllib.parse import unquote, urlsplit

import pypdf
from defusedxml.ElementTree import fromstring
from pydantic import BaseModel, Field, model_validator

from pergamon.description_match import excerpts, search_description
from pergamon.errors import PergamonError, UpstreamRejected
from pergamon.http import HttpGateway

HOST = "publicdata.usac.org"
ALLOWED_HOSTS: tuple[str, ...] = (HOST,)
_PATH_PREFIX = "/EPC/Prd/Form470/"
_ALLOWED_SUFFIXES = (".pdf", ".xlsx", ".docx")

# Parse guards, in addition to the gateway's own response-size limit. USAC Form 470
# attachments are small; the caps bound pathological files instead of normal ones.
MAX_PDF_PAGES = 500
MAX_XLSX_CELLS = 200_000
MAX_XLSX_SHEETS = 50
MAX_DOCX_TEXT_CHARS = 5_000_000
EXCERPT_CHARS = 450

_DOCUMENT_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


class DocumentUnsupported(PergamonError):
    status_code = 415
    code = "document_unsupported"


class DocumentTooLarge(PergamonError):
    status_code = 413
    code = "document_too_large"


class DocumentParseFailed(PergamonError):
    status_code = 422
    code = "document_parse_failed"


class DocumentRequest(BaseModel, extra="forbid"):
    """One grounded USAC Form 470 attachment URL and what to look for in it."""

    url: str
    phrase: str | None = Field(default=None, min_length=1, max_length=300)
    max_matches: int = Field(default=8, ge=1, le=20)

    @model_validator(mode="after")
    def check_url(self) -> DocumentRequest:
        parsed = urlsplit(self.url)
        if parsed.scheme != "https":
            raise ValueError("Only HTTPS document URLs are allowed")
        if self.phrase is not None and not self.phrase.strip():
            raise ValueError("Supply a non-blank phrase or omit it.")
        if parsed.netloc.lower() != HOST:
            raise ValueError(f"Document URLs are grounded to {HOST}, not {parsed.hostname}")
        if parsed.query or parsed.fragment or parsed.username or parsed.password:
            raise ValueError("Document URLs must not carry a query, fragment or credentials")
        path = parsed.path
        if not path.startswith(_PATH_PREFIX):
            raise ValueError(f"Document path must start with {_PATH_PREFIX}")
        parts = path[len(_PATH_PREFIX) :].split("/")
        if len(parts) != 3:
            raise ValueError("Document path must be <application number>/<BEN>/<file name>")
        application, ben, file_name = parts
        if not application.isdigit() or not ben.isdigit():
            raise ValueError("Application number and billed entity number must be numeric")
        decoded = unquote(file_name)
        if any(char in decoded for char in ("/", "\\", "\x00")):
            raise ValueError("The attachment must be a single file name.")
        if not file_name.lower().endswith(_ALLOWED_SUFFIXES):
            raise ValueError(
                f"Only {'/'.join(_ALLOWED_SUFFIXES)} documents are supported: {file_name!r}"
            )
        return self


class DocumentCitation(BaseModel, extra="forbid"):
    """A verbatim excerpt with its location and the fetch provenance of the file."""

    url: str
    page: int | None = Field(default=None, ge=1)
    sheet: str | None = None
    cell: str | None = None
    paragraph: int | None = Field(default=None, ge=1)
    excerpt: str = Field(min_length=1, max_length=EXCERPT_CHARS)
    fetched_at: datetime
    digest: str

    @model_validator(mode="after")
    def check_location(self) -> DocumentCitation:
        located = [self.page is not None, self.cell is not None, self.paragraph is not None]
        if sum(located) != 1:
            raise ValueError("Exactly one of page, cell or paragraph must locate the excerpt")
        if (self.sheet is None) != (self.cell is None):
            raise ValueError("A spreadsheet citation needs both sheet and cell")
        return self


class DocumentReport(BaseModel, extra="forbid"):
    """What one published document contains, with citations for what was found."""

    url: str
    format: Literal["pdf", "xlsx", "docx"]
    status: Literal["matched", "not_found", "no_text"]
    fetched_at: datetime
    digest: str
    size_bytes: int = Field(ge=0)
    pdf_pages: int | None = None
    sheets: list[str] | None = None
    paragraph_count: int | None = None
    matches: list[DocumentCitation] = Field(default_factory=list)
    truncated: bool = False
    notes: list[str] = Field(default_factory=list)


class _OpenpyxlWorksheet(Protocol):
    title: str

    def reset_dimensions(self) -> None: ...

    def iter_rows(self, *, values_only: bool) -> Iterator[tuple[object, ...]]: ...


class _OpenpyxlWorkbook(Protocol):
    sheetnames: list[str]

    def __getitem__(self, name: str) -> _OpenpyxlWorksheet: ...

    def close(self) -> None: ...


class _OpenpyxlModule(Protocol):
    def load_workbook(
        self,
        filename: io.BytesIO,
        *,
        read_only: bool,
        data_only: bool,
    ) -> _OpenpyxlWorkbook: ...


def _load_openpyxl() -> _OpenpyxlModule:
    """Load openpyxl lazily; typed through the protocol above so mypy never needs stubs."""
    try:
        return cast(_OpenpyxlModule, importlib.import_module("openpyxl"))
    except ImportError as exc:
        raise DocumentParseFailed(
            "Reading spreadsheets needs openpyxl. Install the package dependency."
        ) from exc


def _find_excerpt(text: str, phrase: str | None) -> str | None:
    """Whitespace-normalized verbatim window around the first phrase hit, else the head."""
    normalized = " ".join(text.split())
    if not normalized:
        return None
    if phrase is None:
        return normalized[:EXCERPT_CHARS]
    return search_description(normalized, phrase).excerpt


def _sniff(url: str, data: bytes) -> Literal["pdf", "xlsx", "docx"]:
    """Detect the real format from content and refuse a URL that claims another."""
    claimed = urlsplit(url).path.rsplit(".", 1)[-1].lower()
    if data.startswith(b"%PDF-"):
        actual = "pdf"
    elif data[:4] == b"PK\x03\x04":
        try:
            with zipfile.ZipFile(io.BytesIO(data)) as bundle:
                names = set(bundle.namelist())
                if sum(member.file_size for member in bundle.infolist()) > 50_000_000:
                    raise DocumentTooLarge("Expanded Office content exceeds 50 MB.")
        except zipfile.BadZipFile as exc:
            raise DocumentUnsupported("The attachment is not a readable zip document") from exc
        if "word/document.xml" in names:
            actual = "docx"
        elif "xl/workbook.xml" in names:
            actual = "xlsx"
        else:
            raise DocumentUnsupported("The attachment is a zip archive but not a xlsx or docx")
    else:
        raise DocumentUnsupported("The attachment is not a PDF, xlsx or docx document")
    if actual != claimed:
        raise DocumentUnsupported(
            f"The URL names .{claimed} but the content is {actual}; refusing the mismatch"
        )
    return cast(Literal["pdf", "xlsx", "docx"], actual)


@dataclass(frozen=True, slots=True)
class _Parsed:
    matches: list[DocumentCitation]
    truncated: bool
    notes: list[str]
    has_text: bool
    pdf_pages: int | None = None
    sheets: list[str] | None = None
    paragraph_count: int | None = None


def _read_pdf(
    data: bytes,
    *,
    url: str,
    fetched_at: datetime,
    digest: str,
    phrase: str | None,
    max_matches: int,
) -> _Parsed:
    try:
        reader = pypdf.PdfReader(io.BytesIO(data), strict=False)
        if reader.is_encrypted:
            raise DocumentParseFailed("The PDF is encrypted and its text cannot be read")
        pages = list(reader.pages)
    except pypdf.errors.PdfReadError as exc:
        raise DocumentParseFailed(f"The PDF could not be parsed: {exc}") from exc
    notes: list[str] = []
    truncated = len(pages) > MAX_PDF_PAGES
    if truncated:
        notes.append(f"Parsed only the first {MAX_PDF_PAGES} of {len(pages)} pages")
    has_text = False
    matches: list[DocumentCitation] = []
    for number, page in enumerate(pages[:MAX_PDF_PAGES], start=1):
        try:
            text = page.extract_text() or ""
        except (pypdf.errors.PdfReadError, ValueError) as exc:
            raise DocumentParseFailed(f"PDF page {number} text extraction failed: {exc}") from exc
        if text.strip():
            has_text = True
        normalized = " ".join(text.split())
        if not normalized:
            continue
        passages = excerpts(normalized, phrase) if phrase else iter([normalized[:EXCERPT_CHARS]])
        for excerpt in passages:
            matches.append(
                DocumentCitation(
                    url=url, page=number, excerpt=excerpt, fetched_at=fetched_at, digest=digest,
                )
            )
            if len(matches) >= max_matches:
                break
        if len(matches) >= max_matches:
            break
    if not has_text and not matches:
        notes.append("No extractable text; OCR is not supported")
    return _Parsed(
        matches=matches,
        truncated=truncated,
        notes=notes,
        has_text=has_text,
        pdf_pages=len(pages),
    )


def _read_xlsx(
    data: bytes,
    *,
    url: str,
    fetched_at: datetime,
    digest: str,
    phrase: str | None,
    max_matches: int,
) -> _Parsed:
    module = _load_openpyxl()
    workbook = module.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
    try:
        sheet_names = workbook.sheetnames
        notes: list[str] = []
        truncated = len(sheet_names) > MAX_XLSX_SHEETS
        if truncated:
            notes.append(f"Read only the first {MAX_XLSX_SHEETS} of {len(sheet_names)} sheets")
        matches: list[DocumentCitation] = []
        has_text = False
        scanned = 0
        for name in sheet_names[:MAX_XLSX_SHEETS]:
            sheet = workbook[name]
            # Formatting can extend to the last Excel column past the actual pricing table.
            sheet.reset_dimensions()
            for row_number, row in enumerate(sheet.iter_rows(values_only=True), start=1):
                for column_number, value in enumerate(row, start=1):
                    scanned += 1
                    if scanned > MAX_XLSX_CELLS:
                        truncated = True
                        notes.append(f"Stopped after {MAX_XLSX_CELLS} cells")
                        break
                    if value is None:
                        continue
                    cell_text = str(value)
                    if cell_text.strip():
                        has_text = True
                    excerpt = _find_excerpt(cell_text, phrase)
                    if excerpt is None:
                        continue
                    has_text = True
                    matches.append(
                        DocumentCitation(
                            url=url,
                            sheet=name,
                            cell=f"R{row_number}C{column_number}",
                            excerpt=excerpt,
                            fetched_at=fetched_at,
                            digest=digest,
                        )
                    )
                    if len(matches) >= max_matches:
                        break
                if len(matches) >= max_matches or scanned > MAX_XLSX_CELLS:
                    break
            if len(matches) >= max_matches or scanned > MAX_XLSX_CELLS:
                break
    finally:
        workbook.close()
    if not has_text and not matches:
        notes.append("No readable cell values; OCR is not supported")
    return _Parsed(
        matches=matches,
        truncated=truncated,
        notes=notes,
        has_text=has_text,
        sheets=sheet_names[:MAX_XLSX_SHEETS],
    )


def _read_docx(
    data: bytes,
    *,
    url: str,
    fetched_at: datetime,
    digest: str,
    phrase: str | None,
    max_matches: int,
) -> _Parsed:
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as bundle:
            info = bundle.getinfo("word/document.xml")
            if info.file_size > MAX_DOCX_TEXT_CHARS:
                raise DocumentTooLarge(
                    f"The Word document body is {info.file_size} characters uncompressed, "
                    f"above the {MAX_DOCX_TEXT_CHARS} limit"
                )
            with bundle.open("word/document.xml") as member:
                xml = member.read(MAX_DOCX_TEXT_CHARS + 1)
    except (zipfile.BadZipFile, KeyError) as exc:
        raise DocumentUnsupported("The .docx attachment is not a readable Word document") from exc
    if len(xml) > MAX_DOCX_TEXT_CHARS:
        raise DocumentTooLarge(
            f"The Word document body exceeds the {MAX_DOCX_TEXT_CHARS} character limit"
        )
    try:
        root = fromstring(xml)
    except (ValueError, SyntaxError) as exc:
        raise DocumentParseFailed(f"The Word document XML could not be parsed: {exc}") from exc
    matches: list[DocumentCitation] = []
    has_text = False
    truncated = False
    paragraph_count = 0
    for number, paragraph in enumerate(root.iter(f"{_DOCUMENT_NS}p"), start=1):
        paragraph_count += 1
        text = "".join(node.text or "" for node in paragraph.iter(f"{_DOCUMENT_NS}t"))
        if text.strip():
            has_text = True
        excerpt = _find_excerpt(text, phrase)
        if excerpt is None:
            continue
        has_text = True
        matches.append(
            DocumentCitation(
                url=url,
                paragraph=number,
                excerpt=excerpt,
                fetched_at=fetched_at,
                digest=digest,
            )
        )
        if len(matches) >= max_matches:
            break
    notes: list[str] = []
    if not has_text and not matches:
        if paragraph_count == 0:
            notes.append("No paragraphs were readable in the document body")
        else:
            notes.append("No extractable text; OCR is not supported")
    return _Parsed(
        matches=matches,
        truncated=truncated,
        notes=notes,
        has_text=has_text,
        paragraph_count=paragraph_count,
    )


async def read_document(http: HttpGateway, request: DocumentRequest) -> DocumentReport:
    """Fetch one grounded USAC attachment and cite where its text lives."""
    result = await http.get(request.url, allowed_hosts=ALLOWED_HOSTS)
    if not 200 <= result.status_code < 300:
        raise UpstreamRejected(
            f"USAC returned HTTP {result.status_code} for the document",
            upstream_status=result.status_code,
        )
    try:
        return await asyncio.to_thread(_parse, request, result.content)
    except (zipfile.BadZipFile, KeyError, ValueError, SyntaxError, OSError) as exc:
        raise DocumentParseFailed(f"Could not read attachment: {exc}") from exc


def _parse(request: DocumentRequest, data: bytes) -> DocumentReport:
    document_format = _sniff(request.url, data)
    fetched_at = datetime.now(UTC)
    digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
    parsed: _Parsed
    if document_format == "pdf":
        parsed = _read_pdf(
            data,
            url=request.url,
            fetched_at=fetched_at,
            digest=digest,
            phrase=request.phrase,
            max_matches=request.max_matches,
        )
    elif document_format == "xlsx":
        parsed = _read_xlsx(
            data,
            url=request.url,
            fetched_at=fetched_at,
            digest=digest,
            phrase=request.phrase,
            max_matches=request.max_matches,
        )
    else:
        parsed = _read_docx(
            data,
            url=request.url,
            fetched_at=fetched_at,
            digest=digest,
            phrase=request.phrase,
            max_matches=request.max_matches,
        )
    if len(parsed.matches) == request.max_matches:
        parsed.notes.append("Match limit reached. Later passages may have been omitted.")
    if parsed.matches:
        status = "matched"
    elif parsed.has_text:
        status = "not_found"
    else:
        status = "no_text"
    return DocumentReport(
        url=request.url,
        format=document_format,
        status=status,
        fetched_at=fetched_at,
        digest=digest,
        size_bytes=len(data),
        pdf_pages=parsed.pdf_pages,
        sheets=parsed.sheets,
        paragraph_count=parsed.paragraph_count,
        matches=parsed.matches,
        truncated=parsed.truncated or len(parsed.matches) == request.max_matches,
        notes=parsed.notes,
    )
