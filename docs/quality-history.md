# Quality history

Each scheduled run of [`monitor.py`](../scripts/acceptance/monitor.py) writes one `checks.json`. `history.py` reads several of those files offline and writes one JSON comparison you can publish. It never calls a source, reads a remote location or needs a credential.

```sh
uv run --frozen python scripts/acceptance/history.py run-1/checks.json run-2/checks.json ... \
  --output quality-history.json [--min-samples 3]
```

Exit code 0 means the file was written. Exit code 2 means an input was rejected and nothing was written. The reason goes to standard error.

## Reproduce the published comparison

The [website](https://marklernrebar.github.io/pergamon/coverage.html) displays the [published comparison](assets/check-history.json). It combines local checks from 0.5, 0.6 and 0.7 with GitHub Actions runs [49135572551](https://github.com/MarkLernReBar/pergamon/actions/runs/49135572551) and [49150396171](https://github.com/MarkLernReBar/pergamon/actions/runs/49150396171). All five samples for each of twelve operations passed, so all tied on the observed success rate. Sort the timing columns to compare the measured responses. The [operation index](operation-checks.md) covers the wider registry.

```sh
uv run --frozen python scripts/acceptance/history.py docs/benchmarks/*/checks/*.json docs/assets/checks.json --output history.json
cmp history.json docs/assets/check-history.json
```

The [scheduled checks](https://github.com/MarkLernReBar/pergamon/actions/workflows/provider-checks.yml) produce new artifacts. The website displays a dated snapshot. Include failed checks when preparing a later comparison. To measure answer accuracy under matched conditions, use the [paired evaluation](comparison.md).

## What counts

Every input goes through `monitor.Report`. A report is rejected if it lacks any of the twelve monitored operations, repeats one, or marks a sample as passed without fresh and cached evidence. A report from a run that monitored a different set of operations is rejected, not skipped. Reports without a time zone are rejected.

A **valid check** is a passed row: the operation returned the expected fields when fetched fresh, and a second request returned the same evidence from the cache. A report holds one sample per operation, so `samples` is the number of distinct runs.

Two files for the same run (same `version` and `checked_at`, same content) count once and raise `duplicates_ignored`. Two different files that claim the same run are an error.

## Output fields

| Field | Meaning |
| --- | --- |
| `schema_version` | Always `1`. |
| `min_samples` | The `--min-samples` value used for ranking. |
| `first_checked_at`, `last_checked_at`, `versions` | Taken from the reports. The file contains no generation date, so the same inputs give identical bytes. |
| `duplicates_ignored` | Input files dropped as repeats of a run already counted. |
| `reports[]` | One entry per counted run: `sha256` of the input file bytes, `version`, `checked_at`. |
| `operations[]` | One entry per operation, ordered by `rank`, then unranked operations by name. |

Each operation has:

| Field | Meaning |
| --- | --- |
| `provider`, `capability` | The operation. |
| `samples`, `valid`, `failed`, `valid_rate` | Counts of runs. `valid_rate` is `valid / samples`, rounded to 4 places. |
| `rank` | 1 is best. Ties share a rank and the next rank is skipped. `null` when `samples < min_samples`. |
| `unranked_reason` | Set whenever `rank` is `null`, for example `1 of 3 reports needed`. |
| `hosts` | Hostnames contacted by valid checks. |
| `fresh`, `cached` | `samples`, `median_ms`, `min_ms`, `max_ms` for valid checks only. All `null` when there are none. |
| `observations[]` | One row per run: `report` (matches a `reports[].sha256`), `passed`, `records`, `fresh_ms`, `cached_ms`, `failure`. |

Ranking uses only `valid_rate`. Timing never affects the rank, and the two timings are never combined. A failed run keeps its row with `passed: false`, `fresh_ms` and `cached_ms` set to `null`, and a `failure` category. It is excluded from the timing statistics. `failure` is one of `http_status`, `transport`, `unexpected_shape`, `check_failed` or `unknown`. The raw error text is never copied.

The output omits request options, response hashes, retrieval times of individual rows, raw errors and file names. Hostnames, versions and hashes are pattern-checked before writing.

## Limitations

- Every operation is checked once per report, so all operations in a comparison share one sample size. Ranking is by `valid_rate` alone and does not weigh the number of samples. Below `min_samples` nothing is ranked.
- A rate near 1.0 on few runs is weak evidence. The default `--min-samples 3` is a publication setting and says nothing about how many runs are enough.
- `valid_rate` measures whether the fixed example for each operation worked. It is not uptime, not accuracy on arbitrary questions and not coverage.
- Timing is measured from one runner to the source and then to the local cache. It reflects that network path and the local hardware.
- Reports are only as old as the retained artifacts. GitHub Actions keeps them for 14 days.
- A report from before the current set of monitored operations is rejected. Compare runs that share the set.
- The hash pins the input bytes but does not prove who produced them. Download the files from the repository's own workflow runs.

## Website use

Read `operations[]` in the order given. Show `valid` out of `samples` beside any rank, and show `unranked_reason` instead of a rank when `rank` is `null`. Show `fresh.median_ms` and `cached.median_ms` as separate columns. Link a run's detail through `reports[]`.
