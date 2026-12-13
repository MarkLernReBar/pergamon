# Public filings snapshot (`edgar-snapshot`)

US filing research without any request to SEC.gov. The provider reads a local store that
`pergamon-filings` fills from a public, keyless Hugging Face dataset. It is a separate
provider from `sec`: different source, different guarantees, and its answers say so.

| Capability | Answers |
|---|---|
| `issuers.search` | Issuer by name, ticker or CIK, with SIC code, exchanges, state, fiscal year end |
| `filings.history` | Every filing for a CIK back to 1994, newest first, with form and date filters and paging |
| `financials.concept` | XBRL facts for one taxonomy concept and unit, newest period first, one `Observation` per fact |

## Source, terms and attribution

- Dataset: [`syncster-data/economic-data`](https://huggingface.co/datasets/syncster-data/economic-data),
  folder `sec/` ([README](https://huggingface.co/datasets/syncster-data/economic-data/blob/main/sec/README.md)).
  Tables used: `sec/submissions/companies`, `sec/submissions/filings`, `sec/companyfacts/facts`.
- The README describes the data as "public-domain U.S. government data, re-hosted unchanged except
  converted from TSV/JSON to zstd Parquet", "not affiliated with or endorsed by the SEC". The
  dataset card's own license field is `other`. Public access is not a license: this provider relies
  on the README's public-domain statement about the SEC data and does not claim any more.
- Every result carries the attribution text, the license string, the pinned dataset revision and
  its `last_modified`, and source URLs that point at that revision on Hugging Face.
- Filing document links (`document_url`) are plain references to `sec.gov/Archives`. Nothing here
  fetches them.
- The README says `submissions` is a snapshot taken at download time, with no date given. Filing history and facts
  report the newest filing dates in the issuer’s imported records so
  staleness is visible. This is not live SEC data and is not direct SEC proof.

## Why pyarrow

The dataset ships only zstd Parquet and its viewer API is disabled, so no JSON endpoint exists.
Importing needs `pyarrow` to read Parquet footers and single column chunks over HTTP range
requests. It is an optional extra; the adapter and the store do not require pyarrow.

## Fill a store

```sh
uv run --extra filings pergamon-filings import --store ./filings --cik 320193
export PERGAMON_FILINGS_DIR="$PWD/filings"
uv run pergamon-filings show --store "$PERGAMON_FILINGS_DIR"
```

Set the directory in the environment of the CLI, MCP server or API. Only imports need the filings extra.
Use a separate directory per revision and restart the server after switching stores. The gateway reads this local dataset without caching responses, so a narrower import immediately changes the results.

| Command | Does |
|---|---|
| `snapshot` | Print the dataset revision, date and terms. Writes nothing. |
| `import --store D --cik N ...` | Issuer row, all filings and all XBRL facts for each CIK. `--tables` limits it; `--tag T` keeps only those facts. |
| `issuers --store D --name TEXT / --cik N` | Add issuers by name substring so `issuers.search` can find them. |
| `show --store D` | Row counts, revision and what was imported per CIK. |

Behaviour to rely on:

- A store is pinned to one dataset revision. Importing after the dataset changed is refused until
  you use a new directory, so snapshots are never mixed.
- The first filings or facts import builds a per-revision index of numeric CIK ranges per Parquet
  part (about 40 MB of footers and one column, 512 parts, cached in the store). Parquet statistics
  for `cik` are text, so `10` sorts before `9`; the index is built from the column itself.
- Only parts whose range holds the CIK are opened, and only parts whose `cik` column matches have
  their other columns read. A transfer budget (`--max-mb`, default 200) stops a run with an error.
- Redirects are followed only to `huggingface.co`, `*.huggingface.co` and `*.hf.co`.
- Exit codes: `0` ok, `1` error, `2` the import ran but a CIK had no issuer row, filings or facts
  (the JSON `problems` list says which). A CIK is never recorded as imported with zero rows.

## Use it

```sh
uv run pergamon records '[{"provider":"edgar-snapshot","capability":"issuers.search","options":{"ticker":"AAPL"}},{"provider":"edgar-snapshot","capability":"filings.history","options":{"cik":"320193","form":"10-K","filed_to":"2002-12-31","limit":5}},{"provider":"edgar-snapshot","capability":"financials.concept","options":{"cik":"320193","concept":"AccountsPayableCurrent","unit":"USD","form":"10-K","limit":5}}]' --limit 5
```

Answers never pass off missing data as empty data:

- A CIK that was not imported raises `not_found` ("not evidence that none exist"), not `[]`.
- `issuers.search` covers only imported issuers; every answer lists `issuers_in_store` and the
  import scopes, and a miss raises `not_found` with those numbers.
- A facts import made with `--tag` is recorded as filtered; asking for another concept says so.
- `coverage` on filings and facts gives the rows imported, the newest date in the snapshot and the
  import time.

Portability: the store is one SQLite file, `public_filings.sqlite`. Copy it to use the provider
offline elsewhere. Your selection of issuers may itself be sensitive. Keep the database out of source control.

## Verified sample (2026-12-13, real data, no SEC.gov request)

Fresh store, one command, dataset revision `10990903244941e14a354db9882057f32968a2a7`
(last modified 2026-11-09T01:40:29Z):

```
import --store /tmp/pf_store --cik 320193
  filings 2270 (part-00013), facts 25135 (part-00052), problems []
  1617 requests, 75.0 MB total including the one-time index
import --cik 789019 --tag Revenues --tag RevenueFromContractWithCustomerExcludingAssessedTax
  filings 4531, facts 165; 78 requests, 19.5 MB; 8 s  (index reused)
issuers --name "apple inc"
  4 issuers (0000320193, 0001252277, 0001269529, 0001614084); 20.8 MB, 4 s
```

Read back through the adapter:

- `issuers.search ticker=AAPL` → Apple Inc., CIK 0000320193, SIC 3571 Electronic Computers, Nasdaq.
- `filings.history cik=320193 form=10-K filed_to=2002-12-31` → 7 filings from 1994–2002 including
  `0001047469-02-007674` (2002-12-19), `0000912057-00-053623` (2000-12-14) and
  `0000912057-99-010244` (1999-12-22); the oldest filing in the store is 1994-01-26;
  newest in the snapshot is 2026-10-22. The most recent filing behind the imported XBRL facts is dated 2026-07-31.
- `financials.concept cik=320193 concept=AccountsPayableCurrent unit=USD form=10-K` → 34 facts;
  period ending 2024-09-28 is 68,960,000,000 USD from accession `0000320193-24-000123`
  (filed 2024-11-01), matching Apple's reported figure. The same fact repeats in later filings
  that restate it; each row carries its own accession so the repeats are visible.

## Not covered

- No online mode: a query for a CIK never imported fails rather than fetching it. Import is a
  deliberate, bounded step.
- `companyfacts` has no dimensional (segment) data; amended filings appear as their own rows.
- Insider (Forms 3/4/5), 13F and financial-statement tables in the same dataset are not used.
- Importing was tested on Python 3.12 with pyarrow from a disposable environment, against the
  real dataset once and against a mocked Hugging Face in the tests (`pytest.importorskip`-style
  skip when pyarrow is absent). Hugging Face rate-limit behaviour under many parallel imports was
  not measured; a 429 stops the run with an error and the next run resumes the index.
