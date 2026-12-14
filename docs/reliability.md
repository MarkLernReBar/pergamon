# Pergamon 0.3 verification · December 12, 2026

This is a historical report for the 0.3 registry. See [the 0.4 evaluation](benchmarks/0.4/README.md) for plain-language questions, refresh checks and known failures.

Pergamon 0.3 returned the expected evidence in **18 live MCP tasks**. A repeat check of public catalogs found **three operations still unavailable**. For a specific research question, check the returned source status and retrieval time before using a record. All results here are samples from one environment.

[Get the skills](skills.md) · [Inspect individual answers](field-accuracy.json) · [Check routing](routing-evaluation.json) · [Read the load measurements](live-benchmark.json)

## Real questions, checked answers

The [answer suite](../scripts/verify_answers.py) launched the compact MCP server over stdio and made 30 tool calls. Eighteen tasks passed 357 checks covering identity, amounts, dates, units, provenance, follow-ups and failure handling. The SEC task was skipped because no contact address was configured. The recorded MCP server version comes from the MCP SDK.

| Task | Evidence checked |
| --- | --- |
| Resolve a paper across indexes | Crossref and Europe PMC returned the same DOI. The research response grouped the records under one work. |
| Verify an organization | US and UK charity numbers, LEI disambiguation, Brazilian CNPJ, EU VAT and FDIC certificate lookups returned the expected identities. |
| Follow a location to weather | Matched a ZIP code to a place, verified coordinates and compared Celsius and Fahrenheit observations. Checked ambiguous cities separately. |
| Reopen a search result | Verified museum objects, Open Library works, Federal Register documents, a federal award and a live job listing. |
| Compare dated records | Checked exchange rate direction, Treasury units and a UK parliamentary member ID. |
| Ask for absent records | Two missing IDs returned `not_found`. A mixed request retained the valid result and reported `partial`. |

Four development runs returned partial evidence on the DOI task. Europe PMC was slow. Exact DOI research now uses a fielded query and a smaller response. Its default timeout is 35 seconds. An explicit timeout overrides that default. The [passing run](field-accuracy.json) still took about 32 seconds for that lookup. Other sources can finish independently.

## Skills and field trials

All [14 task examples](skill-checks.json) returned data through the CLI, 38 records in total. The general guide and provider builder bring the [directory](skills.md) to 16. A clean wheel installation served all 16 guides over MCP and fetched the Ford Foundation by EIN. The Docker image returned *Water Lilies* for Art Institute object 16568.

Four agents using installed skills and the CLI worked through 16 questions. One inferred too much from an empty list of follow-up calls. We clarified that a company record cannot prove branch coverage. A second agent answered four follow-up questions, leaving overseas branches unresolved, explaining a public register's limits for employment checks, citing a timestamped central bank release and opening the correct museum object. The trial also exposed a CLI input mismatch. The CLI now accepts the same `{"calls":[...]}` request as HTTP. These qualitative trials identified defects. The answer suite above is the reproducible correctness check.

## Finding the right operation

A hit means the expected provider and operation appeared in the search results. It does not establish that an agent selected it or answered the question correctly. Each question lists the acceptable operations. A correct abstention returns no candidates for a task outside the registry.

| Question set | First choice | Within three | Correct abstentions |
| --- | ---: | ---: | ---: |
| Field set before changes | 113 / 143 | 125 / 143 | 5 / 11 |
| Field set after tuning | 127 / 143 | 139 / 143 | 11 / 11 |
| Field set on the 0.9 replay | 128 / 143 | 139 / 143 | 11 / 11 |
| Separately authored set on first exposure | 53 / 63 | 62 / 63 | 6 / 10 |
| Same set after correcting unrelated action requests | 53 / 63 | 62 / 63 | 10 / 10 |

The 0.8 and 0.9 replays both put the expected operation first for 26 of 30 specialist questions and in the first three for all 30. The [original questions](../scripts/discovery_specialist.json) and expected operations stayed fixed.

Only the first run of the separately authored set was blind. The field baseline used the in-process registry. The final measurements use the HTTP search endpoint. Five supported questions still missed the top three, including a remote job search and a biomedical literature query. Use a specific provider or operation when you know it. [First results](verification/routing-first.json) and [final rankings](routing-evaluation.json) include the misses.

## Source availability

The [earlier release checks](free-sources.md) and the rechecks below measure different runs. Historical coverage is 1,862 externally exercised operations, one local feed directory and two credentialed operations without live verification, CourtListener and OpenStates. The full registry has 1,431 providers. All 1,865 operations have explicit primitive mappings. The 17 kinds include a general `Entity` for less structured data. Use the full response to retain provider-specific attributes.

| Repeat check | Outcome | Receipts |
| --- | --- | --- |
| 1,267 catalog searches and 331 row reads | 1,590 / 1,598 on the first pass | [All attempts](verification/portals-20261212T160504886772.jsonl) |
| Eight failed operations | Four recovered | [Second pass](verification/portals-20261212T161207595950.jsonl) |
| Remaining four | One recovered, three unresolved | [Third pass](verification/portals-20261212T162434927209.jsonl) |
| Specialist expansion | 91 / 91 cases across 67 operations | [Specialists](verification/adapters-20261212T161207594689.jsonl) |
| Free alternatives | 35 / 35 distinct examples across 33 operations | [Alternatives](verification/alternatives-20261212T162058936208.jsonl) |

The last check returned HTTP 502 for `portal-dani-kolrada-gov-ua`. The checks for `portal-datasets-up-edu-pe` and `portal-data-brin-go-id` timed out. All three affect dataset search. The other 1,595 operations returned records on at least one attempt. The specialist and alternative groups overlap. This run did not repeat every older specialist check.

The checks use a real local server and public publishers. They require nonempty output, identifiers, attribution and matching compact evidence. Each row reader was exercised on one dataset. The receipts include identifier hashes in place of raw publisher rows. Successful retrieval does not prove that an alternative supplies every commercial field or establish long-term availability.

## Load and payload size

The [benchmark](../scripts/benchmark_live.py) ran against a local Uvicorn server with an in-memory cache. Five cold lookups verified a DOI, a nonprofit, NYC licenses, a postal code and an artwork. Cold latency ranged from 57.9 to 319.5 ms. A separate burst of 16 requests for the same uncached DOI produced one miss, 15 cache hits, identical normalized answers and one retrieval timestamp. This measures coalescing through response provenance. There was no independent publisher-side counter.

Twelve workers made **48,954 warm HTTP requests in 60 seconds**. Every response reported a cache hit. There were zero errors. Throughput was 815.84 requests per second, median latency 12.49 ms and p95 latency 16.75 ms. This measures local cache traffic. It does not predict sustained upstream throughput or production capacity.

The five full responses totaled 41,797 bytes. The compact responses totaled 6,892 bytes, about 84% smaller before compression. This is a byte comparison on a small sample. Compact responses intentionally omit fields and mark shortened values.

## Reproduce

Use Python 3.12 and uv in a checkout. The first group runs locally, including real socket tests for publisher backoff and a replay of all 227 routing questions.

```sh
uv sync --locked --extra dev
make check
```

The next commands make real requests. The benchmark warms a local cache before load. The last command selects one publisher. Omitting the provider filter from the portal check contacts more than a thousand publishers.

```sh
uv run --frozen python scripts/verify_answers.py --output answers.json --timeout 150
uv run --frozen python scripts/benchmark_live.py --workers 12 --duration 60 --coalescing-callers 16 --json load.json
uv run --frozen python scripts/verify_parity.py adapters
uv run --frozen python scripts/verify_parity.py alternatives
uv run --frozen python scripts/verify_parity.py portals --provider portal-data-cityofnewyork-us
```

For discovery alone, start `uv run --frozen pergamon serve` and run `uv run --frozen python scripts/evaluate_routing.py http://127.0.0.1:8000 --output routing.json` in another terminal. Inspect the questions as well as the score.
