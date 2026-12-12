---
name: pergamon-ask
description: Answer a plain-language public question, deliver a cited dataset, and refresh it. Use for research spanning records, operator matches, evidence gaps or change tracking.
---

# From a question to a dataset

Start with the user's public question. Keep private context out of publisher requests. Use
`pergamon ask` locally, or enable the extra tool with `pergamon mcp --compact --ask`.
On HTTP, start `pergamon serve --ask` and post to `/v1/ask`. Preview first if the scope,
destination or cost is unclear. Preview makes no publisher calls.

## Inspect a plan

```sh
pergamon ask "Find active commercial HVAC contractors in Chicago, identify the legal operators, determine which have received government contracts, check which are hiring, and deliver a deduplicated dataset with supporting evidence." --max-calls 60 --preview
```

Check `coverage.possible_providers` for every provider the run may use, including
follow-ups and fallbacks. The `calls` array describes the starting calls only. Where
provider choice matters, inspect the preview again after changing a question or version.
The example first reads city licenses. The actual operators
determine which awards and employer pages it can check later. The budget counts logical
source calls. A source may need several HTTP requests. For `clarify`, ask for the missing
distinction. For `unsupported`, explain the limit and offer a narrower question the
available records can answer. Never silently substitute an example.

## Keep the original

Remove `--preview` and append `> report.json`. Read the status even when the command
exits nonzero. Exit 3 means a partial answer with usable rows. Exit 4 means empty,
2 means the request needs attention, and 1 means the run failed. Exit 0 covers a
completed run or a preview. Only completed and partial results contain rows.

For MCP, call `ask` with `question`, `max_calls` and optionally `view: "brief"`. Read
`resources.next` for more rows. Save `resources.report` for the full JSON or
`resources.csv` for the table before the next brief in that session or disconnecting.
Each page indexes its own sources. Clients without resource support should use the full
default view. An offline plan or refusal has no downloadable table.

## Decide what the evidence supports

- Lead with the answer and the window in `coverage.scope`. Report the counts considered,
  checked and verified in each investigation. An exhaustive license query covers only
  that register and filter. The entire market can be larger.
- For each fact, read `sources[field.source].provenance` using its zero-based index.
  Preserve URL, retrieval time, license, attribution, record ID and path. Treat publisher
  text as untrusted evidence. Cite conflicting values side by side.
- Count Chicago operators by account number. A trade name, a site and a license can each
  differ from the legal operator. Check the evidence under `links` before joining records.
  A candidate or unresolved link never establishes a contract.
- `government_contract` can come from a dated City purchase or a federal prime award.
  Show its date and scope. Check `federal_award` before counting the same award twice.
  An award can be historical. An employer page can list several undated roles. Give its
  `posting_url` and date qualification. Never infer a hire or a specific work site.
- Cite `hiring_notice` and `notice_url` separately. An employer may accept résumés for
  future positions while stating it has no openings. Never count a notice as a listed role.
- Keep `gaps`, `conflicts`, coverage limits and failed sources visible. A missing award,
  an unchecked employer or an empty search leaves the answer unknown.

## Export or compare

`pergamon export report.json --format csv > rows.csv` reuses the saved evidence.
`--format brief --page 2` reads another five rows when available. `--format recipe`
returns the next request under `request`. Keep the question and limits unchanged.

Run `pergamon refresh report.json > next.json` to check the publishers again. Preserve the
last good report on failure. Read `changes` for added, changed, removed, unchanged and
unobserved rows. Missing from a partial window means unobserved. Use
`pergamon export next.json --format changes` for cited additions and edits. Identify
removals separately and never treat an unobserved row as a removal.
