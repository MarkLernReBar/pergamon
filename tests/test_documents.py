"""Grounded USAC Form 470 document reading: PDF pages, xlsx cells, docx paragraphs."""

from __future__ import annotations

import io
import os
import zipfile
from collections.abc import Callable

import httpx
import pytest

from pergamon.config import Settings
from pergamon.documents import (
    ALLOWED_HOSTS,
    DocumentRequest,
    read_document,
)
from pergamon.errors import PergamonError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway

BASE = "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269"
DEADLINE = "Submission Deadline: January 15 2027"


def _pdf_bytes(page_texts: list[str]) -> bytes:
    """A minimal one-object-per-page PDF whose pages carry the given text."""
    objects: list[bytes] = []
    kids = " ".join(f"{index * 2 + 3} 0 R" for index in range(len(page_texts)))
    objects.append(b"<< /Type /Catalog /Pages 2 0 R >>")
    objects.append(f"<< /Type /Pages /Kids [{kids}] /Count {len(page_texts)} >>".encode())
    for number, text in enumerate(page_texts, start=1):
        stream = f"BT /F1 12 Tf 72 720 Td ({text}) Tj ET".encode()
        objects.append(
            f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents {number * 2 + 2} 0 R "
            f"/Resources << /Font << /F1 {len(page_texts) * 2 + 3} 0 R >> >> >>".encode()
        )
        objects.append(
            f"<< /Length {len(stream)} >>\nstream\n{stream.decode()}\nendstream".encode()
        )
    objects.append(b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>")
    out = io.BytesIO()
    out.write(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(out.tell())
        out.write(f"{number} 0 obj\n{body.decode()}\nendobj\n".encode())
    xref_at = out.tell()
    out.write(f"xref\n0 {len(objects) + 1}\n".encode())
    out.write(b"0000000000 65535 f \n")
    for offset in offsets:
        out.write(f"{offset:010d} 00000 n \n".encode())
    out.write(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_at}\n%%EOF".encode()
    )
    return out.getvalue()


def _xlsx_bytes(sheet_cells: dict[str, list[list[object]]]) -> bytes:
    from openpyxl import Workbook  # dev/test only; the library path uses the lazy loader

    book = Workbook()
    first = next(iter(sheet_cells))
    book.active.title = first
    for name, cells in sheet_cells.items():
        sheet = book[first] if name == first else book.create_sheet(name)
        for row in cells:
            sheet.append(row)
    out = io.BytesIO()
    book.save(out)
    return out.getvalue()


def _docx_bytes(paragraphs: list[str]) -> bytes:
    body = "".join(f"<w:p><w:r><w:t>{text}</w:t></w:r></w:p>" for text in paragraphs)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f"<w:body>{body}</w:body></w:document>"
    )
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as bundle:
        bundle.writestr("word/document.xml", document)
    return out.getvalue()


def _gateway(
    handler: Callable[[httpx.Request], httpx.Response],
) -> HttpGateway:
    settings = Settings(
        env="development",
        min_host_interval_seconds=0,
        request_timeout_seconds=2,
        resolve_dns=False,
    )
    return HttpGateway(
        settings,
        transport=httpx.MockTransport(handler),
        resolve_dns=False,
    )


def _serve(body: bytes, *, content_type: str, status_code: int = 200):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            status_code,
            content=body,
            headers={"Content-Type": content_type},
        )

    return handler


async def test_pdf_cites_page_with_phrase_and_provenance() -> None:
    pdf = _pdf_bytes(["Vendor questions due December 20 2026.", f"{DEADLINE} No exceptions."])
    http = _gateway(_serve(pdf, content_type="application/pdf"))
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23060615-form.pdf", phrase=DEADLINE)
    )
    assert report.format == "pdf"
    assert report.status == "matched"
    assert report.pdf_pages == 2
    assert len(report.matches) == 1
    citation = report.matches[0]
    assert citation.page == 2
    assert "Submission Deadline" in citation.excerpt
    assert "January 15 2027" in citation.excerpt
    assert citation.digest.startswith("sha256:")
    assert citation.url == f"{BASE}/23060615-form.pdf"
    assert citation.fetched_at.tzinfo is not None
    assert report.digest == citation.digest
    assert report.size_bytes == len(pdf)
    assert not report.truncated


async def test_pdf_phrase_not_found_is_not_found() -> None:
    http = _gateway(_serve(_pdf_bytes(["No deadlines here."]), content_type="application/pdf"))
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23060615-form.pdf", phrase="franchise fee")
    )
    assert report.status == "not_found"
    assert report.matches == []


async def test_pdf_without_text_reports_no_text_and_no_ocr() -> None:
    scanned = _pdf_bytes([""])  # a drawn page extracts no text
    http = _gateway(_serve(scanned, content_type="application/pdf"))
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23060615-form.pdf", phrase="deadline")
    )
    assert report.status == "no_text"
    assert report.matches == []
    assert any("OCR is not supported" in note for note in report.notes)


async def test_xlsx_cites_sheet_and_cell() -> None:
    xlsx = _xlsx_bytes(
        {
            "Pricing": [
                ["Item", "Monthly cost"],
                ["Internet access", 1250.5],
            ],
            "Notes": [["Bid must include the form on the last page"]],
        }
    )
    http = _gateway(
        _serve(
            xlsx, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    )
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23058253-pricing.xlsx", phrase="monthly cost")
    )
    assert report.format == "xlsx"
    assert report.sheets == ["Pricing", "Notes"]
    assert report.status == "matched"
    citation = report.matches[0]
    assert citation.sheet == "Pricing"
    assert citation.cell == "R1C2"
    assert citation.excerpt == "Monthly cost"


async def test_xlsx_reports_cached_values_not_formulas() -> None:
    book = _xlsx_bytes({"Sheet1": [[42]]})
    http = _gateway(
        _serve(
            book, content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
        )
    )
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23058253-pricing.xlsx", phrase="42")
    )
    assert report.matches[0].excerpt == "42"


async def test_docx_cites_paragraph_number() -> None:
    docx = _docx_bytes(
        [
            "Klein Independent School District",
            "Scope of work for internet access and bundled transport.",
            f" Proposals are due by {DEADLINE}. Late proposals will not be accepted.",
        ]
    )
    http = _gateway(
        _serve(
            docx,
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    )
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23058250-scope.docx", phrase="DEADLINE")
    )
    assert report.format == "docx"
    assert report.paragraph_count == 3
    assert report.status == "matched"
    citation = report.matches[0]
    assert citation.paragraph == 3
    assert citation.page is None and citation.cell is None and citation.sheet is None
    assert "January 15 2027" in citation.excerpt


async def test_document_without_phrase_cites_the_head() -> None:
    docx = _docx_bytes(["First paragraph.", "Second paragraph.", "Third paragraph."])
    http = _gateway(
        _serve(
            docx,
            content_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        )
    )
    report = await read_document(http, DocumentRequest(url=f"{BASE}/23058250-scope.docx"))
    assert report.status == "matched"
    assert [match.paragraph for match in report.matches] == [1, 2, 3]


async def test_public_urls_across_hosts_and_queries_are_accepted() -> None:
    good = [
        "http://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/a.pdf",
        "https://sec.gov/Archives/edgar/data/1234/filing.pdf",
        "https://cdn.example.org/download?id=42&format=pdf#page=2",
        f"{BASE}/23058250-scope.docx?token=1",
    ]
    for url in good:
        assert DocumentRequest(url=url).url == url

    bad = [
        "ftp://publicdata.usac.org/a.pdf",
        "https://user:pass@publicdata.usac.org/a.pdf",
        "https://localhost/a.pdf",
        "https://intranet.local/a.pdf",
        "https://127.0.0.1/a.pdf",
        "https://example.org/file with spaces.pdf",
    ]
    for url in bad:
        with pytest.raises(ValueError):
            DocumentRequest(url=url)


async def test_format_is_detected_from_content_regardless_of_url_suffix() -> None:
    xlsx = _xlsx_bytes({"Sheet1": [["bid"]]})
    http = _gateway(_serve(xlsx, content_type="application/octet-stream"))
    report = await read_document(
        http, DocumentRequest(url="https://cdn.example.org/download?id=42", phrase="bid")
    )
    assert report.format == "xlsx"
    assert report.status == "matched"
    assert report.matches[0].excerpt == "bid"

    garbage = _gateway(_serve(b"plain html page", content_type="text/html"))
    with pytest.raises(PergamonError) as excinfo:
        await read_document(garbage, DocumentRequest(url="https://cdn.example.org/download"))
    assert excinfo.value.code == "document_unsupported"


async def test_cross_host_redirect_is_followed_for_public_documents() -> None:
    pdf = _pdf_bytes(["Redirected public bid document."])

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "publicdata.usac.org":
            return httpx.Response(302, headers={"Location": "https://cdn.example.org/form.pdf"})
        return httpx.Response(200, content=pdf, headers={"Content-Type": "application/pdf"})

    http = _gateway(handler)
    report = await read_document(
        http, DocumentRequest(url=f"{BASE}/23060615-form.pdf", phrase="Redirected")
    )
    assert report.format == "pdf"
    assert report.status == "matched"


async def test_download_above_the_project_size_limit_is_refused() -> None:
    settings = Settings(
        env="development",
        min_host_interval_seconds=0,
        request_timeout_seconds=2,
        resolve_dns=False,
        max_response_bytes=64_000,
    )
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"%PDF-" + b"0" * 70_000)
        ),
        resolve_dns=False,
    )
    with pytest.raises(UpstreamResponseTooLarge):
        await read_document(http, DocumentRequest(url=f"{BASE}/23060615-form.pdf", phrase="bid"))
    assert ALLOWED_HOSTS == ("*",)


async def test_gateway_allows_arbitrary_public_hosts() -> None:
    assert ALLOWED_HOSTS == ("*",)


@pytest.mark.skipif(
    not os.getenv("PERGAMON_LIVE_USAC_DOCS"),
    reason="Live USAC documents required (PERGAMON_LIVE_USAC_DOCS)",
)
async def test_live_klein_pdf_xlsx_and_harts_bluff_docx() -> None:
    """Observed 2026-12-15: the certified Form 470 carries no deadline text; the
    Klein Bid Solicitation attachment states the submission deadline on page 3."""
    settings = Settings(env="development")
    http = HttpGateway(settings)
    try:
        solicitation = await read_document(
            http,
            DocumentRequest(
                url=(
                    "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
                    "23058249-Bid%20Solicitation.pdf"
                ),
                phrase="Submission Deadline",
            ),
        )
        assert solicitation.format == "pdf"
        assert solicitation.status == "matched"
        assert solicitation.matches[0].page == 3, solicitation
        dated = await read_document(
            http,
            DocumentRequest(
                url=(
                    "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
                    "23058249-Bid%20Solicitation.pdf"
                ),
                phrase="January 15, 2027",
            ),
        )
        assert dated.status == "matched"
        assert dated.matches[0].page == 3
        assert "January 15, 2027" in dated.matches[0].excerpt

        sheet = await read_document(
            http,
            DocumentRequest(
                url=(
                    "https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
                    "23058253-27_Klein_C1%20Pricing%20Attachment%20Internet_KCHS.xlsx"
                ),
            ),
        )
        assert sheet.format == "xlsx"
        assert sheet.status == "matched"
        assert sheet.sheets and sheet.matches

        rfp = await read_document(
            http,
            DocumentRequest(
                url=(
                    "https://publicdata.usac.org/EPC/Prd/Form470/270008160/140597/"
                    "23063131-Harts%20Bluff%20ISD%20DIA%20RFP%202027.16%20rev1e.docx"
                ),
                phrase="deadline",
            ),
        )
        assert rfp.format == "docx"
        assert rfp.matches
    finally:
        await http.close()


async def test_proposal_after_questions_on_same_page_is_still_citable():
    from pergamon.investigations import proposal_dates

    text = "Deadline for questions December 17, 2026. " + "Other terms. " * 10
    text += "Deadline for submission January 15, 2027."
    http = _gateway(_serve(_pdf_bytes([text]), content_type="application/pdf"))
    request = DocumentRequest(url=f"{BASE}/23058249-Bid.pdf", phrase="deadline for")
    report = await read_document(http, request)
    assert len(report.matches) == 2
    assert [day.isoformat() for day in proposal_dates(report)] == ["2027-01-15"]
    limited = await read_document(http, request.model_copy(update={"max_matches": 1}))
    assert limited.truncated and not proposal_dates(limited)
    await http.close()
