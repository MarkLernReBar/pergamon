# Give independent publishers fixed identities

## Context

An agent could select a generic catalog protocol but could only query the few sites configured by its operator. A published list of possible endpoints could not tell an agent what was ready to call.

## Decision

Register one fixed HTTPS origin per tested publisher, with a shared dataset search schema per protocol. Enable row reads only for publishers with a live sample. Rank these catalogs separately from specialized APIs and combine results for catalog questions. Retain generic adapters for operator-defined origins. Use an explicit alternative request for commercial services. Keep sample inputs separate from executable calls.

## Consequences

Publisher IDs are stable across deployments. A catalog search verifies access to metadata. It does not establish row-level access to every dataset. Shared infrastructure and syndicated datasets mean that provider counts are not measures of independent corroboration. Each shipped origin needs a maintained example, attribution, host approval and a live check. Revisit them when publishers change domains or retire datasets.

## Alternatives

One generic adapter would hide geographic coverage from discovery. One adapter per dataset would inflate the count and change every time a publisher updated its catalog. Taking arbitrary URLs from agents would bypass the fixed host contract.
