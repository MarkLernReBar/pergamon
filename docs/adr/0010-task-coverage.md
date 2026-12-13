# Separate task coverage, discovery and verified execution

## Context

A provider count treats a catalog search and a specialist record lookup alike.
A registered operation can require credentials or return records that describe
a different subject. A pasted publisher link can identify a source without
identifying a supported lookup.

## Decision

Maintain a typed task directory in the package. It identifies a starting
operation and the evidence needed to answer the task, including narrower
substitutes and gaps. Expose it locally over CLI, HTTP and an MCP resource.
Generate the website copy from the same data and reject stale operation IDs.

Use the registered publisher's domain for offline discovery. Convert recognized
record URLs to typed calls only when the supported identifier can be retained.
A pasted URL is never itself a fetch destination. Let the gateway validate and
execute the resulting call. Keep the five compact MCP tools unchanged.

Record discovery, fresh reads, cached reads and answer checks separately.
Retain first attempts when tuning the parser. A replay establishes regression
coverage. Transferring to fresh wording requires a separate evaluation.

## Alternatives and consequences

A single ranking by provider count or call success would obscure missing
fields and wrong entities. Ranking by a small number of historical checks
would overstate present availability. The task directory needs editorial
review as coverage changes. An exact operation link lets clients inspect
the current inputs and terms even between evaluations.
