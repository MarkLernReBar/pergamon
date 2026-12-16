# Find a business, a person and a reason to look now

A distributor selling into Chicago restaurants can start with a dated change in a city record. A sales researcher with a list can start with a name and city. Both can check the original evidence before using the result.

[Install Pergamon](setup.md) or [edit a prospect request](https://marklernrebar.github.io/pergamon/workflows.html#prospect). Live reads run on your machine. The public editor displays saved business fields and builds requests locally.

## Find newly issued licenses

```sh
task='Find new retail food licenses in Chicago, IL from 2026-11-01 to 2026-12-14'
pergamon agent "$task" --limit 20 --max-pages 7
pergamon agent "$task" --limit 20 --max-pages 7 --run --csv events.csv
```

The preview shows which publishers will receive the request. In a December 16, 2026 run, the seven pages held 126 distinct license events across 125 city accounts. An account can hold multiple licenses. Use `account_number` to group events by account and `site_number` within an account for locations. Counts can change as the city updates its records.

The workflow looks up the [license](https://data.cityofchicago.org/Community-Economic-Development/Business-Licenses/r5kz-chrr) and [listed principals](https://data.cityofchicago.org/Community-Economic-Development/Business-Owners/ezma-pppn) by city account number. Each row carries the business name, address, event date and available names and roles. `field_sources` identifies the record, field, URL and retrieval time. A listing may identify an organization. Check the role before assuming who makes a purchase.

Use `Find relocated tax services licenses in Chicago, IL from 2026-11-01 to 2026-12-14` for changes of location. Both searches filter on the city's issued status (`AAI`), issue dates inclusive and initial application (`ISSUE`) or change of location (`C_LOC`). The text can match a legal name, trading name, license description or activity. Renewals are excluded. A license can change at an existing business. The record alone cannot establish a founding date, opening date or buying intent.

## Check a location against business directories

Pass a license export directly to the batch command. Select rows of interest first to limit the number of public requests. Keep the header.

```sh
pergamon prospects events.csv
pergamon prospects events.csv --run --csv checked.csv
```

The first command previews every input offline. The second searches AllBiz, BBB and Yellow Pages by name and locality. The event's `row_key` becomes `input_id`. Keep the events file for its original citations. Compare `input_address` with `prospect_headquarters` and inspect `prospect_site_match` and `prospect_site_reason`. Only `match` supports linking that candidate to the licensed site. `different` and `unresolved` keep the candidate separate. A missing listing leaves the event intact.

A Chicago sample showed why. Chicago City Day School matched on name and street address. A Pazza Pizza search returned a Sedgwick Street listing for a Roscoe Street license. The second result was flagged as a different site.

## Start with your own list

Save a UTF-8 CSV with `name` and `location`. Optional `id` preserves a local key. `website` and `phone` constrain the match locally. The company name and location go to the directories. Review the data before running.

```csv
id,name,location,website
dallas,Magnetic Ticket,"Dallas, TX",magticket.com
austin,Clarke Kent Plumbing,"Austin, TX",
```

```sh
pergamon prospects accounts.csv
pergamon prospects accounts.csv --run --csv accounts-checked.csv
```

The output keeps each nonblank input row, including duplicates and failures. A company with several candidate sites gets several rows. Check `input_status`, `input_errors`, `prospect_missing_evidence` and `prospect_conflicting_evidence` before importing anything. An empty result means no match in the checked windows. A timeout can be retried by running the affected input again. Output files must be new.

## Start with a name or a category

```sh
pergamon agent "Enrich Magnetic Ticket in Dallas, TX" --run --csv company.csv
pergamon agent "Find plumbers in Austin, TX" --limit 3 --run --csv sites.csv
```

In company mode the query can be a partial name. In market mode Pergamon samples candidate sites from the three publishers, searches missing directories by company name, then opens selected profiles. A category can include adjacent trades. The ordering favors agreement across directories, named contacts and a listed phone. It does not measure willingness to buy.

Listings need compatible names and site evidence to join. A shared local phone, a full address or a business domain with agreeing locality can support a match. Conflicting locations keep branches apart. Review directory-specific fields and `identity_links`. Conflicting phone numbers stay in the evidence and leave the common phone field blank. Directory emails, titles, employee ranges and sales estimates can be stale. Verify employment and addresses independently. No command sends outreach or updates a CRM.

## Use an agent

Pass this object to MCP `research` for an offline preview.

```json
{"topic":"agent","query":"workflow prospect","inputs":{"mode":"market","query":"commercial refrigeration contractors","location":"Austin, TX"},"limit":3}
```

After checking scope, pass the returned `run` object to `research`. Use `result.prospect_totals` to see gaps, `citation` to inspect one result and `export` for the full table. On a license row, pass `directory_preview` for a separate lookup. Compare the street addresses. Use `next_search` for more license events and `next_page` to inspect saved results locally. [Save or refresh a session](agent-sessions.md).

The agent defaults to three sites or events. A directory lookup starts with three searches and may read three profiles per site. Market discovery can add two name searches per site. A license page reads events and their count, then follows up to five pages of 20 principal records. Check `coverage` for limits and failures. A partial result can produce a useful file and returns exit code 3. Directory results are bounded samples.

In Python the same operations work without running a server.

```python
from pathlib import Path
from pergamon.local import Local

with Local() as client:
    plan = client.agent({"query": "Enrich Magnetic Ticket in Dallas, TX"})
    print(plan.preview.calls)
    batch = client.prospects(Path("accounts.csv"))
    print([(row.id, row.status) for row in batch.rows])
```

Use `client.agent(plan.run)` for a ready plan or `client.prospects(Path("accounts.csv"), run=True)` for a live batch. The TypeScript client accepts the same [prospect workflow inputs](../clients/typescript/README.md) through a local gateway.
