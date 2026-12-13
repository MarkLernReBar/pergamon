# Pergamon 0.8 · Seven reusable watchlists

On December 13, 2026, seven [recipes](../../assets/recipes.json) returned 40 rows from public sources. We exported those rows with citations and refreshed the same inputs immediately. All 40 rows were unchanged. This checks repeatability over a short interval. It says nothing about future availability or the completeness of a search.

## What the records showed

| Open a recipe | Rows | Observation and scope |
| --- | ---: | --- |
| [Software releases](https://marklernrebar.github.io/pergamon/workflows.html#recipe/software-releases) | 4 | GitHub’s latest published release for uv and the newest of three PyPI entries both showed 0.13.15. The two timestamps differed. A recent upload can be a prerelease or later be yanked. |
| [Bank branches](https://marklernrebar.github.io/pergamon/workflows.html#recipe/branch-deposits) | 11 | The FDIC profile and ten Montana offices shared certificate 342. The offices reported a combined 606,268 thousand US dollars on June 30, 2024. That is $606,268,000 across those rows. The current institution profile has a different time scope. |
| [Unemployment](https://marklernrebar.github.io/pergamon/workflows.html#recipe/monthly-unemployment) | 6 | Eurostat showed seasonally adjusted unemployment rates of 3.2%, 3.3%, 3.3% for Germany and 7.6%, 7.5%, 7.4% for France from January to March 2024. Figures can be revised. |
| [Solar research](https://marklernrebar.github.io/pergamon/workflows.html#recipe/solar-research) | 5 | Crossref reported 11 incoming citations for [one article](https://doi.org/10.1016/j.solener.2023.112152) with a November 2023 publication month. Check the journal separately for peer review. |
| [Photo credits](https://marklernrebar.github.io/pergamon/workflows.html#recipe/photo-credits) | 2 | Openverse returned two distinct Flickr pages with attribution and a CC BY 2.0 license link. Verify the license and credit on the original page before reuse. |
| [Contractor licenses](https://marklernrebar.github.io/pergamon/workflows.html#recipe/contractor-licenses) | 2 | Washington reported distinct license numbers for one business identifier. The active license showed a 2028 expiration and the re-licensed record showed a 2020 expiration. Retain both identifiers and the status of each. |
| [Hospital beds](https://marklernrebar.github.io/pergamon/workflows.html#recipe/hospital-beds) | 10 | Ten Oregon reports in the 2024 CMS file had over 300 total beds. Salem Hospital reported 585 total beds for the period ending June 30, 2025. These are historical reported counts. Current bed availability is unknown. |

The first software watchlist returned a partial result. The full project history for uv exceeded the gateway’s 5 MB response limit. The published recipe reads the [PyPI project feed](https://docs.pypi.org/api/feeds/#project-releases-feed) for recent uploads. Use [release metadata](https://docs.pypi.org/api/json/#get-a-release) for a known version. The response limit still applies to full histories.

## What was checked

[Gallery results](gallery.json) record the input hash, response and CSV hashes, counts and change reports. The runner previews each recipe without publisher requests, compares the plan with the executed calls, requires records from every watchlist source, and checks the returned URLs against observed requests. It compares every exported row key and each field’s record ID, path and source URLs with the report. Export makes no publisher requests. A refresh must bypass the cache. The request counts cover the first read. The public file excludes raw responses and CSV contents.

[Operation trials](operation-trials.json) cover nine new operations, including the separate PyPI version lookup. All nine returned records, with 21 records retained across ten publisher requests. The test starts with an uncached agent call to `/v1/records` and compares up to three record IDs, titles and types per operation with a second read through `/v1/scrape`. The second read must come from cache and cite the same sources. The trial checks retrieval and mapping for the published inputs. It does not grade generated answers.

We also checked a page boundary with tied values. Three pages of Oregon reports with at least one bed returned 25, 25 and 10 unique reports. Sorting the 61 reports from an independent state query by bed count and report ID after applying the same filter produced the same 60 IDs in the same order. This checks one release and state.

## Repeat the checks

Run from a checkout with the development dependencies installed. These commands contact public publishers. A later run can return different records.

```sh
uv run --frozen python scripts/acceptance/recipes.py --gallery --output /tmp/gallery.json
uv run --frozen python scripts/acceptance/recheck_operations.py --release 0.8 --output /tmp/operations.json
```

Append `--only branch-deposits` to the first command or `--only fdic-banks:deposits.branches` to the second for a single example. Use a new output path for each run. Keep the [original receipts](gallery.json) with the release that produced them.
