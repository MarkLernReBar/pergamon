# Share validation, evidence and skills across clients

## Context

A misspelled filter could pass execution after preview rejected it. A request for fresher data could reuse an older cache entry. An agent also lost feed dates and interpreted missing follow-up links as evidence about a company. Client-specific instructions and retry behavior made these problems harder to diagnose.

## Decision

Use registry validation before execution and planning, including configured aliases. Compare cache age with explicit freshness requests and version the cache namespace so previous projections expire independently. Carry publisher retry delays through structured errors. Honor them per host within a gateway process. Give Europe PMC a 35-second default for slow DOI searches, while keeping explicit operator timeouts authoritative.

Represent feed and OAI repository metadata as datasets with follow-up calls. Ship task guides from one canonical skills directory and expose them as MCP resources, HTTP reads and CLI commands. Accept the same records request body in the CLI as in the API, including preview mode.

## Consequences

Previously ignored unknown fields now fail validation. The first load after the cache version change fetches fresh data. An agent can retrieve just the guide it needs. Backoff is local to the running process, so independently started clients do not coordinate waits. Regenerate and test the packaged guides after edits.

## Alternatives

Separate guides for each client could drift. Registering a tool per task would enlarge discovery responses, and a global timeout increase would delay unrelated sources.
