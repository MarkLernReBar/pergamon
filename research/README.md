# Research inventory

This directory holds Pergamon's provider research: the public integration plan we
use to qualify a source before writing an adapter. It is planning material, not a
runtime feature and not a data product.

## Sources to add for sales and market research

[`gtm-sources.md`](gtm-sources.md) ranks sources Pergamon does not have yet for company, contact
and market research. It is generated from [`data/gtm_sources.json`](data/gtm_sources.json), where
every entry maps to a record kind in `src/pergamon/primitives.py`. Edit the JSON, then run:

```bash
uv run python research/scripts/check_gtm_sources.py --write
```

## `data/provider_endpoint_plan.json`

1,100 rows, one per entry in the Alexandria provider directory. Each row keeps the
facts needed to decide whether and how to integrate a source:

| Field | Meaning |
|---|---|
| `slug`, `name`, `directory_category` | directory identity and category |
| `access` | `include_free_or_public`, `include_free_registration`, `skip_paid`, `skip_non_data` |
| `source_family` | planned adapter family (public API, sitemap/HTML, Socrata, CKAN, ...) |
| `upstream`, `provider_domain` | host the integration would call |
| `free_endpoint_recipe` | our endpoint plan, explicit when a discovery spike is still needed |
| `self_host_strategy`, `plan_confidence` | what self-hosting means here and how proven the route is |
| `license_class`, `license_and_access_note` | licence/access caveat |
| `tool_count` | directory shape |
| `url`, `guide_url` | provenance: the directory listing this row came from |
| `description` | Pergamon's own integration/access summary, generated from the fields above |

Counts: 979 public/keyless candidates, 17 free-registration candidates, 103 paid or
proprietary exclusions, 1 non-data notice.

Two things the file deliberately does not claim:

- **A planned route is not an endpoint.** 94 recipes are source-specific (traced
  from the provider's own interface); 894 are pattern-inferred and need a discovery
  spike before an adapter exists.
- **Public access is not an open-data licence.** 641 rows carry unverified terms,
  227 are public-sector sources whose reuse terms still need checking, and 128 have
  an explicit upstream licence. Record-level rights still apply.

## Provenance and what is not redistributed

The row identities, categories, access shape and listing URLs come from the public
Alexandria provider directory (`https://alexandria.firecrawl.dev/providers`), read
once and recorded here as mapping metadata. Descriptions, endpoint recipes,
self-host strategies and access/licence notes are Pergamon's own analysis.

This repository does not redistribute the directory's editorial prose, scraped
page text, raw third-party API responses or provider content. There is no copy of
the directory listing snapshot: only per-row planning facts and our own text
remain. Provider data stays with the provider and is fetched by an adapter at use
time, under that provider's terms.

## Regenerate offline

```bash
python research/scripts/build_descriptions.py   # own integration/access text
python scripts/build_catalog_data.py            # package src/pergamon/data/provider_catalog.json
```

Both steps read the committed plan file and make no network requests. Deleting
`src/pergamon/data/provider_catalog.json` and re-running them reproduces it byte for
byte.
