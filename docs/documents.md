# Document reading (`pergamon.documents`)

Cited reading of the published E-rate Form 470 attachments that the `erate` workflow
already discovers. One call fetches one document from USAC publicdata and returns
verbatim excerpts with their location, so an answer about a district's bid deadline,
pricing or scope of work can be checked against the published file.

## Grounded scope

Only `https://publicdata.usac.org/EPC/Prd/Form470/<application number>/<BEN>/<file>`
URLs are accepted, and only `.pdf`, `.xlsx` and `.docx` files. The URL is validated on
the `DocumentRequest`, and the HTTP gateway re-checks the host on every redirect, so a
redirect off `publicdata.usac.org` fails with `UnsafeUpstreamURL` instead of following
somewhere unapproved. The real format is detected from the bytes (magic number, zip
members), and a URL that claims a different extension than the content is refused.

## Read the original solicitation

```sh
pergamon document 'https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/23058249-Bid%20Solicitation.pdf' --phrase 'deadline for'
```

This search finds the question and proposal deadlines on page 3. Verify the current terms on the district’s bid site. With MCP, use `research` with `topic="document"`, the phrase as `query` and the file URL as `inputs.url`. Use `preview=true` for URL validation without a download. The HTTP equivalent is `POST /v1/documents/read` with `url` and `phrase`.

## Interface

```python
from pergamon.documents import DocumentRequest
from pergamon.local import Local

url = ("https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/"
       "23058249-Bid%20Solicitation.pdf")
with Local() as library:
    report = library.read_document(DocumentRequest(url=url, phrase="deadline for"))
    print([(hit.page, hit.excerpt) for hit in report.matches])
```

- `DocumentRequest(url, phrase=None, max_matches=8)` — `phrase` is matched
  case-insensitively as a substring of the extracted text; omit it to sample the
  document's beginning (first PDF page, first non-empty cells, first paragraphs).
  `max_matches` caps citations between 1 and 20.
- `DocumentCitation` — `url`, exactly one location field (`page`, or `sheet` + `cell`
  like `"R2C3"`, or `paragraph`), the verbatim `excerpt` (whitespace-normalized, at
  most 450 characters), plus `fetched_at` (UTC) and `digest` (`sha256:<hex>` of the
  exact bytes read). Every citation repeats the digest so excerpts can be audited
  against the file they came from even after a re-fetch.
- `DocumentReport` — `url`, `format`, `status` (`matched` / `not_found` / `no_text`),
  `fetched_at`, `digest`, `size_bytes`, structure (`pdf_pages`, `sheets`,
  `paragraph_count`), `matches`, `truncated` and `notes`.

## Limits, errors and what it cannot do

- **No OCR.** A PDF (or any document) with no extractable text reports
  `status="no_text"` with a note saying OCR is not supported. It never invents text
  and never silently returns an empty match list for an unreadable file.
- **No macros, formulas or external resources.** Spreadsheets open with cached values
  only (`data_only=True`); formulas are read as their last cached result, never
  evaluated, and `.xlsm` is rejected by the URL check. Nothing in a document is
  fetched or executed: Word bodies are read as XML text, nothing else.
- **Size guards.** The gateway enforces its own `max_response_bytes` download limit.
  Parsing additionally caps PDFs at 500 pages, spreadsheets at 50 sheets and 200,000
  cells, and Word bodies at 5,000,000 characters; hitting a cap sets `truncated` with
  a note instead of failing the whole read.
- **Errors.** `DocumentUnsupported` (415) for a non-PDF/xlsx/docx content or an
  extension/content mismatch, `DocumentTooLarge` (413) for an oversized decompressed
  body, `DocumentParseFailed` (422) for a corrupt or encrypted document, and the
  gateway's own `UpstreamError` family for transport failures. A missing phrase is
  not an error: `status="not_found"` with the provenance intact.

## Dependency

`pypdf` (PDF text) and `openpyxl` (spreadsheet cells, via a lazily imported typed
protocol) are package dependencies; openpyxl is loaded lazily so importing the module
stays cheap and type-checking never needs stubs.

## Agent contract

- Call `read_document` with a URL that came from the `erate` workflow's own evidence
  (the Form 470 PDF, or an attachment listed with the application) — never a URL
  invented from an applicant's name or guessed by pattern.
- Treat a citation as the evidence: quote `excerpt` with its `page` / `sheet`+`cell` /
  `paragraph`, and keep `digest` and `fetched_at` with it. Whitespace inside excerpts
  is normalized, so compare content, not spacing.
- `not_found` means the phrase is absent from the text that exists; check `notes` and
  `truncated` before concluding anything, and re-check the same URL later rather than
  assuming content changed — USAC files are immutable once posted.
- If the USAC site changes its paths or file formats, the fix belongs in the
  `DocumentRequest` validator and `_sniff`, with a new live-evidence observation; do
  not widen the URL pattern to make a failure go away.
- The certified Form 470 application PDF is the FCC form, not the district's request
  for proposals. Deadlines and requirements usually live in the attachments the form
  lists (Bid Solicitation, scope of work); cite those documents directly.
