# Give research jobs a portable, typed recipe

## Context

Topic search can retrieve several separate results. Its caller still has to
choose match keys, decide whether a missing result is meaningful, and design a
refresh. The optional natural-language interface makes those decisions for a
question, but an agent that already knows the task and identifiers should be
able to supply them directly.

## Decision

Expose named workflow recipes through a common runner. Each recipe states the
inputs, starting operations, conditional reads and limits. A preview validates
the inputs and identifies possible publishers locally. Runs use the registered
gateway, preserve source receipts and cite fields with the same row, snapshot
and CSV contracts as question mode. Only a verified identifier can link records
across sources. A search term restricts the candidate set.

Support company profiles, geographically scoped market discovery, employer
openings, public spending, financial history, publications, local licenses
and change tracking. Include example recipes and machine-readable input schemas
in the directory. Expose them through the existing MCP research tool and a
resource so existing compact clients retain their five tools. Keep natural
language interpretation optional.

The caller holds the report. A refresh requires the same recipe and limits,
bypasses the cache, and reports unobserved rows when a page or a failed source
cannot establish removal. Workflows do not persist customer queries or run
in the background. CSV export reads the saved evidence without a second fetch.

## Alternatives and consequences

Separate tools for every job would increase the tool list for every session.
Translating a recipe into English would introduce parsing errors and make
exact replays harder. Named recipes require a new contract and checks for each
new job. The publisher limitations remain visible even when a different
source supplies part of the answer.
