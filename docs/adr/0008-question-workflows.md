# Make question research an explicit choice

## Context

An executable lookup can be the wrong answer. An agent starting from a ZIP code
does not know the coordinates for a forecast. An agent starting from a trade
name may find several legal operators. The earlier [evaluation](0005-question-evaluation.md)
separates finding an operation from returning the requested evidence.

A fresh installation also revealed that showing only the starting postal lookup
left out the provider that would receive the coordinates.

## Decision

Keep the original API and default MCP tools. Opt into automatic research with
`ask` on the CLI or `--ask` at server startup. The server option also enables
question interpretation for `plan`. Use the same typed request, report, in-process
gateway and provider rules in all interfaces. Interpret supported questions
locally. For ambiguous tasks, return a request for the missing distinction.

Generate a list of possible providers when interpreting the question. Disclose
that list with conditional reads and fallbacks in preview. Check it before a
step reaches the gateway. A new path that needs an undeclared provider leaves an
explicit gap. Every attempt that does run keeps a source entry. The call budget
counts logical operations because some adapters perform several network reads.

Each selected value points to a specific record and field. Preserve candidates,
conflicts, missing evidence and unsuccessful sources. Keep report-wide coverage
separate from the denominator for each follow-up. A cohort may be exhaustive
within the requested register even when the employer investigation is partial.

Save a question and a set of row digests with the report. Refresh reuses the same
limits and reads fresh records. Export changes by key and classify missing rows
as unobserved unless the new snapshot proves coverage. The server requires no
shared store of prior research. The [brief view](0007-paged-evidence.md) holds a
single report per MCP session.

## Consequences

The feature can be disabled without migrating data or changing existing callers.
Rules are auditable and work without an inference service. They have limited
language and subject coverage. Clients can still use an explicit source request.
The provider list constrains one execution. Previewing a question does not bind a
different version of the software or another server to an earlier plan.

We considered putting every conditional request in the original plan. It would
require speculative identifiers and coordinates. We also considered returning a
generated narrative alone. That would prevent a client from verifying each cell
and comparing the same operator across runs.
