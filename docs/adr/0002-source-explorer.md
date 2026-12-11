# Generate the public explorer from executable operations

## Context

The integration inventory includes proposed sources. An agent choosing a provider needs to know which operations actually work in this checkout and which local settings each one needs.

## Decision

Publish a static projection of the registry under `docs/assets/providers.json`. Use the gateway's input models to validate live test examples, with stable inputs for cases that normally resolve an ID or use a clock. Build with default settings, independent of the author's environment. Keep original integration notes and listing provenance in the separate research inventory. Rebuild both catalogs offline.

## Consequences

The explorer can run on a static host without provider keys. A preview can validate a request even when the provider is unavailable. Examples can age, particularly individual job postings. Provider changes require regenerating the directory and checking the corresponding live requests.

## Alternatives

A maintained list in the page would drift from the registry. A public execution proxy would send visitors’ queries through a shared service and require managing third-party access and quotas.
