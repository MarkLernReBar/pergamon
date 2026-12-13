# 0014. Keep sample evidence separate from current configuration

## Context

Discovery reported the input schema and missing settings. A caller could not
see whether the operation had ever returned a record. Several reports covered
different subsets of the same catalog. Only twelve operations had repeated,
comparable measurements.

## Decision

Build a dated index keyed by the exact provider and capability during catalog
generation. Package the same evidence in agent discovery and the explorer.
Expose an optional `check` alongside the existing `configuration_error`.
Use observed response URLs for remote record citations. Keep license references
in license metadata. In particular, the EPO terms link remains available in the
license and the full result's `data.terms_url`.

## Consequences

Discovery stays offline and works in an installed wheel. A new operation can
ship without a check. The result of an example on another installation cannot
override a missing local setting. Consumers of EPO results should read license
metadata for terms. A cache version change affects only the two EPO operations.
The report path identifies evidence in the matching source revision.

## Alternatives

Live probes during discovery would disclose searches, delay planning and
consume publisher capacity. Ranking all operations by these historical checks
would compare unlike samples and reward providers that received fewer checks.
Keep timing comparisons in the dedicated recurring sample.
