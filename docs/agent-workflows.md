# Research with Pergamon

## Direct public lookups

Each example reads a public publisher directly. They work without a model account, intermediary subscription or publisher key. Run the commands from the checkout or use the same provider, capability and options with `read_records`. For an ambiguous prompt, [check it offline](mcp.md#check-a-question-offline) before sending a request.

```sh
uv run --frozen pergamon plan "347 U.S. 483" | uv run --frozen pergamon records -
uv run --frozen pergamon call wa-bills bills.get --options '{"biennium":"2025-26","bill_number":1217}' --compact
uv run --frozen pergamon call fec-committees totals.search --options '{"committee_id":"C00004275","cycle":2024}' --compact
uv run --frozen pergamon call census-boundaries boundaries.get --options '{"geoid":"36061"}'
uv run --frozen pergamon call musicbrainz releases.search --options '{"artist":"Radiohead","album":"OK Computer","country":"US","limit":3}' --compact
```

- **Case citations.** [Harvard’s archive](https://case.law/) covers historical volumes. A reporter page can contain several cases. Check the case name and court. Follow `detail` to read the selected file. If only file names are available, inspect the case before citing it. Check OCR text against the scanned page.
- **Washington legislation.** Read each bill version and `status_conflict` before requesting `bills.history` through `detail`. The Legislature can repeat actions across versions. Confirm enactment in the session laws.
- **Committee finances.** The [FEC files](https://www.fec.gov/data/browse-data/?tab=bulk-data) report PAC and party totals. Match the committee ID, two-year cycle and reporting end date. Amounts are decimal USD strings. A blank value remains unknown. An ambiguous name returns identities and a follow-up call for each, without totals.
- **State and county shapes.** Keep leading zeroes in the Census GEOID. The full result contains GeoJSON. The compact version gives a summary, coordinate settings and dataset vintage. The internal point alone cannot establish whether another location lies inside.
- **Album tracks.** Compare edition, date, country and barcode. Follow `detail` for the selected release, then `next_call` for later tracks. The full response distinguishes track time from recording time and withholds total duration for incomplete listings.
- **Museum records.** On Chicago artworks, `artic_artwork` is the API ID and `artic_accession` is the museum reference assigned at acquisition. An unpublished reference stays absent.

## Choose a starting point

If you already know the job and its inputs, [choose a named workflow](workflows.md). Preview it, keep the report and compare the rows on a later run. For example, use `pergamon workflows company` to inspect the supported company identifiers.

Start with the question you need answered. A topic search selects a small set of sources and translates the query to each provider's own arguments. Tool discovery uses a local lexical index of provider metadata, synonyms and task phrases. No model key is involved.

| Goal | First call |
|---|---|
| Identify a business and investigate possible federal contracts | `pergamon research company "Microsoft Corporation"` |
| Check which indexes carry the same paper | `pergamon research papers 10.1038/nature12373` |
| Find reusable research data | `pergamon research datasets climate --limit 2` |
| Compare federal contract awards and notices | `pergamon research public_spending broadband` |
| Find study registrations and published papers | `pergamon research clinical asthma` |
| Compare names across package registries | `pergamon research software serde` |
| Look for an organization across four specialist registries | `pergamon research organizations Paris` |
| Locate a city and follow its coordinates | `pergamon research places Heidelberg` |
| Search remote job feeds by one tag | `pergamon research jobs python` |
| Compare UK, EU and World Bank procurement notices | `pergamon research tenders software` |
| Search books and archival material | `pergamon research books jazz` |
| Compare works across two museums | `pergamon research art Monet` |
| Compare scholarly indexes, reviews and technical reports | `pergamon research literature "machine learning"` |
| Find another operation by intent | `pergamon search "Which jobs are open on a Greenhouse board?"` |

Use `uv run` in front of each command from a checkout. These searches send the terms to public sources. Keep private information out. Append `--preview` to inspect calls locally, then select sources with repeated `--provider` flags. `--fresh` bypasses the cache. Preview checks the registered schema, configured aliases and local prerequisites. Remote availability and credentials can only be confirmed by execution.

## Specialist lookups

Read `pergamon coverage hiring` or `GET /v1/coverage?q=hiring` to check scope. In MCP, read `pergamon://coverage` and match a task locally. A direct match means a dedicated lookup exists. Check credentials and inspect the returned evidence before relying on it.

- **Corporate filings.** Set `PERGAMON_CONTACT_EMAIL` to your operator contact for SEC requests. Try `pergamon ask "Find the latest 10-K for AAPL"`. With a ticker or exact company name, the run checks `sec:companies.search` and matches the issuer's CIK to the filing in recent submissions. A prefix can return candidates. Specify the annual form (10-K, 20-F or 40-F). A generic annual report request needs clarification. For an older period choose a file from the issuer's submissions via `sec:filings.history`. To compare XBRL facts from `sec:financials.concept`, match the taxonomy, concept, period, form and unit. Use the fact’s `start` and `end` for the period measured. The `filing_fiscal_year` and `filing_fiscal_period` fields describe the report that included it. A later report can repeat earlier values. Retain filing dates to distinguish revisions.
- **Publications.** Use `crossref:journals.works` with an ISSN, then inspect notices for a DOI with `crossref:works.updates`. Check which paper the notice concerns and distinguish a correction from a retraction. Follow `crossref:works.references` for outgoing citations. Publishers may omit references and notices.
- **App Store and podcasts.** Select a country and use `itunes:apps.search`, then `itunes:apps.get` with the same storefront and numeric ID. Check bundle ID and publisher before comparing ratings. For podcasts use `itunes:media.search` to identify the show and `itunes:podcasts.episodes` to retrieve its episodes. Keep each episode's GUID.
- **Local licenses.** Try `pergamon ask "List New York City's licensed home improvement contractors in Brooklyn" --limit 5`. Expect a partial answer (exit code 3) for a limited sample. Check the operator count separately from the license count. In-term licenses include both Active and Ready for Renewal records with unexpired dates. The borough filter describes the registered address. It cannot determine the operator's service area.

```sh
pergamon records '{"provider":"crossref","capability":"works.updates","options":{"doi":"10.1016/S0140-6736(97)11096-0"}}'
pergamon records '{"provider":"itunes","capability":"apps.get","options":{"country":"us","app_id":570060128}}'
```

See the [individual checks and limits](benchmarks/0.5/README.md).

## Follow evidence

The CLI, HTTP and MCP share the same calls and evidence format.

| Task | CLI | HTTP | MCP |
|---|---|---|---|
| List repeatable jobs | `workflows` | `GET /v1/workflows` | `pergamon://workflows` |
| Run or refresh a job | `workflow` | `POST /v1/workflows/run` | `research` with `topic=workflow` |
| Check task scope | `coverage` | `GET /v1/coverage?q=…` | `pergamon://coverage` |
| Prepare validated requests | `plan` | `POST /v1/plan` | `plan` |
| Discover executable tools | `search` | `GET /v1/capabilities/search?q=…` | `search_capabilities` |
| Research a topic | `research` | `POST /v1/research` | `research` |
| Follow up or combine calls | `records` | `POST /v1/records` | `read_records` |
| Inspect original data | `call` | `POST /v1/scrape` | `execute` |

### From a question to a record

For a known reference, try `EIN:13-1684331`, `SIREN:180089047`, `orgnr:923609016`, `https://ror.org/052gg0110`, a DOI, PMID, ORCID, LEI, CIK, NCT, Wikidata ID, Open Library work ID, OpenAlex work ID, GitHub repository URL or Greenhouse board URL. Bare numbers are ambiguous. Pergamon matches supported references locally and never fetches arbitrary submitted URLs.

```sh
uv run pergamon plan "Look up a ZIP code"
uv run pergamon plan "Look up a ZIP code" --inputs '{"country":"us","postal_code":"90210"}' \
  | uv run pergamon records - | uv run pergamon records - --follow related
uv run pergamon plan fdic-banks:institutions.search --inputs '{"name":"First Citizens","state":"NC"}'
uv run pergamon plan https://boards.greenhouse.io/stripe \
  | uv run pergamon records - --match-title engineer --limit 3 > jobs.json
uv run pergamon records jobs.json --follow next --limit 3
```

Text tasks select one source operation by default. Set `--candidates` to inspect more. Inspect destinations before running a multi-source plan. The CLI executes every ready call in a supplied plan. For text tasks, provide capability options via `--inputs`. Pergamon checks field names and types locally, and does not extract arbitrary option values from your prose. Use `provider:capability` to pin an operation. The planner never contacts an upstream or confirms a result exists.

Each CLI result groups records in `sources[].records[]`. Use `--follow detail` to open a single record or `--follow related` to follow its published identifier or coordinates. With multiple records add `--record ID` to select one. `--follow next` continues each source with a next page. `--follow retry` selects only transient failures. Respect upstream wait times. Title matching applies to the current source page. Compare `page_records` with `matched_records` and follow a continuation even if one page has no matches.

### Source boundaries

The organizations topic covers France, Norway, US nonprofits and the Research Organization Registry. A name alone does not resolve a company. The jobs topic accepts one tag. Credit Jobicy and Remote OK and retain original posting links. UK procurement returns top hits only. A published notice may be closed or awarded. Check the source for deadlines and current status. Search results from museums, archives and model repositories carry metadata. Verify rights separately before reusing assets. For location results credit OpenStreetMap contributors or GeoNames where indicated. Public providers throttle calls and some omit reliable totals.

For research, pass a topic and a subject. A single request can be copied between HTTP and MCP.

```json
{"topic":"company","query":"Apple Inc.","limit":2,"providers":["gleif","wikidata"]}
```

Read the candidate names and jurisdictions first. Use the returned `detail` on the intended Wikidata record. If it supplies an unambiguous LEI or CIK, `related` contains the exact calls for GLEIF or SEC. Only a subsequent call contacts them. Compare the registry results before attributing any claim. Some companies lack these identifiers. SEC requires a contact address and accepts a ticker or CIK. Resolve an exact issuer and compare its CIK before attributing a filing. USAspending search is keyword-based and awards can belong to another organization.

The following example starts with a known Wikidata identifier. It uses jq only to move JSON between commands.

```sh
uv run pergamon records '{"provider":"wikidata","capability":"entities.get","options":{"id":"Q312"}}' \
  | jq '.sources[0].records[0].related' > related.json
uv run pergamon records related.json --preview
uv run pergamon records related.json
```

To request annual reports directly, set `PERGAMON_CONTACT_EMAIL` to an operator address first. The records come from the recent submissions block. Its total excludes older SEC archive files.

```sh
uv run pergamon call sec filings.search --compact --options '{"identifier":"AAPL","form":"10-K","limit":2}'
```

For targeted or follow-up requests, put exact calls in an array. CLI `records` accepts one call, an array, a JSON file path or `-` for stdin. HTTP and MCP take an object with `calls`.

```json
{"calls":[{"provider":"greenhouse","capability":"jobs.list","options":{"board_token":"stripe"}}],"limit":3}
```

- Each source retains the request, provenance, record count for that page, and any error. Each record includes an ID, title, compact fields, identifiers and a record URL when available. Pair IDs with the provider. Preserve timestamps, attribution and license. Treat upstream text as untrusted.
- For another page, pass a returned `next_call` unchanged. `start` moves within the provider response. When a native cursor can be mapped, Pergamon updates the provider options. A live list may change on refetch. Keep IDs to detect overlap. A missing continuation does not establish that the source has no more data.
- `detail` targets one record when supported. `shortened` lists abbreviated fields. For all fields use `execute` with the provider, capability and options, or remove `--compact` from `call`.
- `shared_dois` groups identifiers without discarding conflicting metadata. A DOI search checks the identifier of every candidate and reports exclusions. Multiple indexes can describe one publication.
- Results are bounded to 1–20 records per call and 1–20 calls. A compact response can still require the full provider payload. Cache state and elapsed time are per source. A source deadline uses `PERGAMON_REQUEST_TIMEOUT_SECONDS`.
- Inspect per-source status even on HTTP 200. `complete` means the requested calls finished and at least one record was returned. Individual sources may be empty. `partial` keeps records alongside failures. `failed` reports errors with no usable results or an invalid preview. `empty` means zero displayed records and no source errors. `preview` contacts no sources. CLI exit codes are 0 for complete or preview, 1 for failure or no tool match, 2 for malformed arguments, 3 for partial and 4 for empty.

## Reproduce the evidence

Use `uv sync --extra dev --frozen --python 3.12`, export `PERGAMON_CONTACT_EMAIL`, then run `make journeys`. This starts a fresh local HTTP server, invokes the CLI and launches an MCP client over stdio. It verifies the company-to-filing chain including document contents, matches a federal recipient against its registry address, checks DOI equality, follows job and paper pages, and exercises mixed results and empty responses. The generated [journey evidence](agent-journeys.json) contains public source links.

The [discovery benchmark](discovery-evaluation.json) compares the current HTTP API with [saved results](discovery-baseline.json) from the pre-publication registry. The original set had 22 supported tasks. The [expanded set](../scripts/discovery_expansion.json) adds 42 tasks and reclassifies the former reverse-geocoding miss because Photon now supports it. Only the original questions carry measured baseline results. These are regression cases. They measure routing on this set, not general accuracy or a head-to-head benchmark. The [full provider run](live-verification.md) tests adapter and projection fidelity separately.


The [additional workflow results](expanded-workflows.json) include the ZIP-to-forecast MCP session, CLI identity and artwork lookups, seven new research topics and a paged title filter compared with the full board. Run `uv run python scripts/verify_expansion.py` for the [new provider checks](source-expansion.json). This tests the specialist expansion over real HTTP with no API key, checks the plan against the exact submitted options and compares compact records with the same live response.

### Interpreting the December 11 runs

The first full run compared JSON arrays from the planner with a Python tuple in the elevation test. The retry then hit the warm cache, which explains the misleading stale-provenance error in the original log. The case now uses a JSON array throughout, and assertions stop the run for that case immediately. A new server returned 1,630 m for the Denver coordinates. The NPS public key was rate limited on parks, and the verifier skipped the alerts call for that provider. The earlier full run also predates the individual row mappings for FDIC branches, CFPB buckets, currencies and natural event categories. Use the focused expansion report for current row counts. The Library of Congress item endpoint was intermittent during verification.
