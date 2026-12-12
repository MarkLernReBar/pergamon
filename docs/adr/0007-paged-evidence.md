# Read a research result in pages

## Context

The first full Chicago report serialized to 77,105 tokens with the o200k_base
tokenizer. Every cited field could be audited, but sending the entire evidence
set to an agent left little room for the user's follow-up. A second query for a
CSV could also change the observed values.

## Decision

Keep full reports as the default. On the opt-in MCP server, an agent can ask
for a brief with five rows per page. It carries report-wide coverage, limits,
errors and changes. Show confirmed cross-source links first, then disputed
rows, with stable ordering within each group. Renumber citations on each
page and preserve the values, source URLs, retrieval times and qualifications.

Return resource links to the next page, the full report, the table when
available and the next request. Hold a single report per session. The next
completed brief, including an empty result, replaces it. Expired references
fail explicitly. Previews, refusals, failed requests and full views leave the
held result intact. The CLI reads the same pages from a saved JSON report.

## Consequences

Resource reads and offline exports reuse the original evidence. Clients
that need persistence or concurrent reports must save each full result.
Reading the brief alone cannot establish a negative finding. An agent that
needs every row can stream the CSV into its own application.

We considered clipping report strings and omitting citations. Both would
make it harder to audit disputed findings. A global collection of saved runs
would require a retention policy, durable storage and access control.
