# Pergamon 0.7 evidence

The [explorer](https://marklernrebar.github.io/pergamon/#sources) and local
discovery now show a dated outcome for every operation in this release.
The [index](../../../src/pergamon/data/operation_checks.json) combines checks from
December 11–13, 2026. Each row uses the newest recorded sample for that operation.

| Latest sample | Operations |
| --- | ---: |
| Retrieved publisher records | 1,898 |
| Read an independent local filing snapshot | 3 |
| Listed configured feeds locally | 1 |
| Blocked before retrieval | 5 |
| Total | 1,907 |

The blocked examples were CourtListener opinions, OpenStates bills and the
SEC company search, historical filings and financial concept operations.
Two other SEC operations have earlier recorded successes. This release made
no direct SEC requests. The [filings guide](../../public-filings.md) explains
how to inspect the archive's coverage and dates.

## Follow the attempted reads

The [trial file](operation-trials.json) preserves 45 attempts on 17 operations,
including the nine that failed. On the latest attempt for each operation, all
17 returned records through the agent interface, with 37 records in the first
windows. The calls made 17 publisher requests in total. The three snapshot
examples used the local Apple import. A single call can involve several requests.

- The first snapshot probe used an incorrect test route. All three attempts
  stopped locally. We used the actual full and compact routes on the next pass.
- A tourism check encountered four locations with five operating periods.
  The verifier now checks each location and each event independently.
- The Peruvian university catalog exhausted four requests. Later the full
  response arrived in 86 seconds. A US housing search took 109 seconds.
  Both timed out when the agent started with an empty cache. The default
  budget for these providers is now 110 seconds. An explicit
  `PERGAMON_REQUEST_TIMEOUT_SECONDS` still takes precedence. The first
  successful cold agent reads took 73 and 71 seconds. A later sample took
  28 seconds and under a second. Latency varies.
- Both EPO patent calls listed a terms page among the URLs that supplied
  records. The check caught the extra URL. The terms remain in the license
  and `data.terms_url`, and both repeated lookups cited only the observed query.

The version field records the package version reported by the development
checkout during each attempt. Early work used the 0.6 version string.
The attempts span code changes. A `full` run started with the full response.
A `compact` run started with the agent interface. Their row limits and elapsed
times differ. The initial failures and later passes describe debugging and
recovery, so their ratio would be a misleading estimate of reliability.

## Reproduce

Import CIK 320193 and set `PERGAMON_FILINGS_DIR` as described in the
[filings guide](../../public-filings.md). The command below contacts public
publishers for the other fourteen operations. To check one operation,
append `--only govuk-search:pages.rank`.

```sh
uv run --frozen python scripts/acceptance/recheck_operations.py --output my-run.json
```

The [runner](../../../scripts/acceptance/recheck_operations.py) starts an empty
gateway and asks for up to three records per operation. It checks observed URLs,
matches IDs, titles and kinds against the full response, and checks that the
second read required no new publisher request. A snapshot read must reference
the data archive and use no network. Records can change between runs.

The [indexing method](../../operation-checks.md) explains the other reports.
The [recurring checks](../../quality-history.md) cover five runs of twelve
operations. All 60 examples passed. For record selection and missed questions,
see the [separate 0.6 trials](../0.6/README.md). These samples do not measure
comparative cost, speed or accuracy against another service.
