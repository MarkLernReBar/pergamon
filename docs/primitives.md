# Pergamon primitive model

Agents need one stable shape across sources. Pergamon keeps the provider payload in `data` and adds a normalized `primitives` array to every execution response.

## Envelope

Every primitive has:

- `id`: provider-scoped stable id;
- `kind`: one of the 17 kinds below;
- `provider`: the Pergamon provider id;
- `title`, `summary`, `url`;
- `identifiers`: source-specific ids such as DOI, PMID, CIK, LEI, NPI, accession, barcode;
- `labels`, `published_at`, `updated_at`;
- `attributes`: provider-specific fields that do not fit the shared model.

## Kinds

| Kind | Use for |
|---|---|
| `publication` | Papers, preprints, DOI records |
| `organization` | Companies, agencies, legal entities |
| `person` | People and public profiles |
| `job_posting` | Normalized job postings |
| `product` | Products and offers |
| `event` | Launches, earthquakes, alerts, meetings |
| `place` | Geocoded places |
| `dataset` | Data packages and distributions |
| `filing` | Regulatory filings |
| `award` | Government awards |
| `observation` | Measurements and time-series points |
| `study` | Clinical studies |
| `compound` | Chemicals and molecular compounds |
| `taxon` | Biological taxa |
| `discussion` | Forum threads, questions, comments |
| `document` | Articles, bills, opinions, reports, web pages |
| `entity` | A typed fallback with `entity_type` for sources without a specialized kind |

`GET /v1/primitives` returns the full JSON Schema. `GET /v1/primitives/coverage` reports which provider capabilities have typed mappers and which use the generic entity fallback.

## Mapping paths

1. Hand-written adapters can return `AdapterResult.primitives` directly.
2. `src/pergamon/primitive_mappers.py` registers typed mappers for existing adapters.
3. Declarative manifests include a `primitive` block with `kind`, `items_path`, `id`, `title`, and field templates.
4. If neither exists, the gateway derives generic `entity` primitives from record-shaped JSON. It does not silently drop records.

## Example

A Crossref `works.search` response keeps the raw `data.items` and adds:

```json
{
  "primitives": [
    {
      "id": "crossref:10.1000/example",
      "kind": "publication",
      "provider": "crossref",
      "title": "Example paper",
      "identifiers": {"doi": "10.1000/example"},
      "authors": ["Ada Lovelace"],
      "doi": "10.1000/example",
      "attributes": {"...": "full Crossref record"}
    }
  ]
}
```

Use `data` when you need exact upstream fidelity. Use `primitives` for cross-provider agent workflows, deduplication, and normalization.
