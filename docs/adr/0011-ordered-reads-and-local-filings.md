# Keep source choice and historical coverage explicit

## Context

An agent may want a single paper from any matching index, or it may need to
compare every source. Direct EDGAR calls require operator identification.
A local mirror can answer historical questions with different freshness and
coverage. Its content can change during a running server's lifetime.

## Decision

Keep parallel reads as the default. For equivalent alternatives let the caller
opt into ordered reads that stop on a matching record. Preserve earlier errors
and preview all destinations. Apply any required DOI before accepting a match.

Expose the imported dataset as `edgar-snapshot`, separately from `sec`.
Import just the requested issuers into a revision-bound SQLite file. PyArrow
is an optional dependency for reading compressed Parquet during import.
Expose the source and cutoff with the records. Skip shared response caching
for this local provider because re-imports can replace earlier coverage.

## Consequences and alternatives

Ordered requests can take longer when several sources fail. Parallel reads
remain useful for corroboration. Automatically replacing a direct SEC call
with a local result would conceal missing current filings. Operators choose
the snapshot explicitly and can copy its store to an offline deployment.

The repository runs a daily read-only quality check against a fixed list of
public examples. This extends the earlier one-time evaluation. No scheduler
runs in self-hosted deployments and no operator queries or settings enter CI.
GitHub Actions keeps each dated report separate from the sample on the site.
