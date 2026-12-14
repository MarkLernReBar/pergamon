# Find a free source for a specific job

[Compare services](https://marklernrebar.github.io/pergamon/#alternatives) · [Browse sources](https://marklernrebar.github.io/pergamon/#sources) · [Machine-readable matches](assets/alternatives.json)

See the [repeat checks](reliability.md) for subsequent recoveries and outages.

Use `pergamon coverage` to review 56 tasks and their limitations. The [0.6 checks](benchmarks/0.6/README.md) cover company relationships, regional business lists, notice contacts, regional trends, historical advertising and closed fleet sales. Review the exact scope before treating public records as a substitute for commercial data.

Version 0.5 added 28 operations including publication metadata, apps, documentation, public profiles, patents, lodging, housing and [offline US filings](public-filings.md). The [specialist guide](agent-workflows.md#specialist-lookups) shows how to pair the calls. Read the [checks](benchmarks/0.5/README.md) for what was verified with each publisher.

Use the name of a service you know. The local planner shows a free operation, an example, the part of the job it covers and what you would still be missing. No credentials for the named service are involved.

```sh
uv run --frozen pergamon plan 'alternative to Apollo' \
  --inputs '{"query":"Microsoft Corporation","field":"entity.legalName","limit":5}' \
  | uv run --frozen pergamon records -
```

The result includes Microsoft Corporation’s LEI `INR2EJN1ERAN0W5ZP974`. Inspect jurisdiction and address before selecting a name match. This lookup does not supply a list of employees or their contact details.

For a local business, the better starting point is often a license register.

```sh
uv run --frozen pergamon plan 'alternative to Openmart' \
  --inputs '{"site":"chicago","query":"Starbuck","industry":"Retail Food","limit":3}' \
  | uv run --frozen pergamon records -
```

Choose from Austin, Calgary, Chicago, Colorado, Delaware, Los Angeles, New York City, Seattle and Washington state. Coverage ranges from legal registrations to premises licenses and food inspections. Austin keeps the latest inspection per facility within the returned page. The same facility can occur on another page. Read each site's identifier and status before counting distinct establishments.

## Using an agent

Ask the compact MCP tool `plan` or POST to `/v1/plan` with `{"task":"alternative to Apollo"}`. Inspect `alternative.value`, `alternative.missing` and `alternative.example`. Supply your own `inputs` and pass the validated `calls` to `read_records`. A plan without required inputs has an empty call list. The example stays separate. A ready call is a local validation result.

A **partial** match answers a narrower version of the original question. **Adjacent** data provides a different signal and cannot establish the requested fact. For example, domain popularity ranks cannot establish traffic volume. Disposable-domain membership cannot validate a mailbox. The Canadian numbering block registry cannot establish the carrier of a ported phone or whether a subscriber can be reached.

The frozen research inventory contains 103 commercial exclusions across 12 categories. All 103 have a suggested route, 74 partial and 29 adjacent. Their original status stays `paid_excluded`. The selector also includes North Data, KVK and PriceCharting, giving 106 choices. These are use-case comparisons, not claims about current vendor pricing.

## Search a publisher and follow the rows

```sh
uv run --frozen pergamon plan 'portal-data-cityofnewyork-us:datasets.search' \
  --inputs '{"query":"Parking Meters Locations and Status","limit":5}' \
  | uv run --frozen pergamon records - --limit 5 > meters.json
uv run --frozen pergamon records meters.json --follow detail \
  --record portal-data-cityofnewyork-us:693u-uax6
```

Use the returned ID when following other searches. Each catalog has a fixed origin and returns metadata with publisher links. Some provide distribution links to files. Pergamon does not follow arbitrary download links. On row-enabled portals, use the returned `detail` to request a bounded page and `next_calls` for another page. A dataset can still be restricted or disappear. Rows are observations from that page. Their IDs include the offset and a content hash, so use publisher keys for joins. Source terms, ordering, update dates and coverage vary.

## What was tested on December 12, 2026

The registry counts each addressable publisher once, even if it offers thousands of datasets. The specialist group includes both dedicated APIs and reusable adapters such as the news reader. Feeds, license registers, individual datasets and alternate names are not additional provider IDs.

| Scope | Providers | Operations | Successful live cases |
| --- | ---: | ---: | ---: |
| [New specialist sources](specialty-checks.jsonl) | 58 | 67 | 91 |
| [New publisher catalogs](publishers-checks.jsonl) | 1,267 | 1,598 | 1,598 |
| [Substitute examples](alternatives-checks.jsonl), overlapping the registry | 33 | 33 | 35 |

The table describes the expansion from 106 providers to 1,431 in 0.3.
The 0.9 registry has **197 specialist providers** and **1,586 catalogs** for a
total of **1,783 providers and 2,831 operations**. [Twelve live examples](benchmarks/0.4/new-operations.json)
cover the seven operations added in 0.4, including a new search on an existing provider.

Of the catalogs, 939 use CKAN, 323 OpenDataSoft, 168 Dataverse and 156 Socrata.
All support dataset search. The 901 row readers passed on one selected dataset
per publisher. That leaves 685 metadata-only catalogs. Multiple publishers can
describe the same dataset.

Publisher names, locations and base URLs were selected and adapted from the [Dateno Data Portals Registry](https://github.com/datenoio/dataportals-registry) under [CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). We filtered the registry to public endpoints, checked browse and keyword responses, removed duplicate hosts and likely mirrors, and packaged the [fixed selection](../src/pergamon/data/publishers.json). The registry license covers directory metadata. Each publisher retains its own data terms.

Each saved check required a nonempty upstream result, typed records, real source URLs, a valid local plan and a matching compact response from the same cached fetch. The checks store timestamps, query options, counts and first identifier hashes without storing raw rows. These are successful checks across runs, not uptime guarantees. Initial portal checks included an invalid JSON response, a dropped connection and timeouts. Three passed on repeat. The endpoint that repeatedly returned invalid JSON and an unreachable anime API were excluded. GDELT rate-limited the first run and passed after a cooldown.

The two [National Park Service calls](parks-checks.json) were also exercised through the gateway with the public demo key. Park search is broad and can return unrelated names before an exact match. Check the park code. OpenStates and CourtListener require separate credentials and have no live pass in this release.

Run a focused check or omit `--provider` to test a group. A full publisher check contacts more than a thousand servers. The runner saves separate timestamped logs under `.live/`, includes failures and exits unsuccessfully on any failed case.

```sh
uv run --frozen python scripts/verify_parity.py alternatives
uv run --frozen python scripts/verify_parity.py portals --provider portal-data-cityofnewyork-us
uv run --frozen python scripts/verify_parity.py adapters --provider business-licenses
```
