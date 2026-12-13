---
name: pergamon-provider-builder
description: Use when adding a new data provider to Pergamon — qualifying a public source, writing the contract-first Pydantic input model and SourceAdapter, registering it in the factory, testing against MockTransport, checking real records and follow-ups, regenerating the catalog, and handling upstream licensing. Works from the research catalog or any public source.
---

# Building a Pergamon provider

Follow the eight steps in order. Each step produces a concrete artifact; the full canonical text
is `docs/adding-a-provider.md` in the repo — this skill is the operational path through it.

## 1. Qualify the source

A provider belongs only if it is a public/keyless source or a legitimate free credential.

- Reject: paid APIs, CAPTCHA gates, paywalled-only routes, login-required anti-bot pages, and
  anything requiring proxy rotation or browser impersonation.
- Record the upstream terms and license before writing code. "Public" is not a license.
- If the planned candidate comes from `research/data/provider_endpoint_plan.json`, respect its `access`
  field: `skip_paid` and `skip_non_data` entries are out. `include_free_or_public` and
  `include_free_registration` are the only candidates, and `include_free_registration` still
  needs a legitimate free credential path.
- Verify the endpoint works with one manual request before committing to the adapter. An entry
  that only "looks" fetchable from the plan is not evidence.

## 2. Choose the implementation path

- For a straightforward JSON REST API, add a declarative manifest at
  `src/pergamon/manifests/<id>.json`. It defines the input JSON Schema, request templates,
  response projection, pagination, optional auth, cache TTL/timeout, and primitive mapping.
  `src/pergamon/manifest.py` validates it and builds the adapter; no Python registration is
  needed. Use `scripts/build_manifest_pack.py` only when editing the generated pack.
  For a new keyless provider, use the optional `publication` block with an existing
  `task` from `scripts/tasks.source.json` and one example per capability in `examples`.
  Each example supplies `capability` and concrete `options`. This registers the examples
  with the live checks and adds the provider to the task when you rebuild the catalog.
- For HTML, multi-step, non-JSON, or complex normalization, write a hand-written
  `SourceAdapter` as below.

## 3. Write the input contract first

Create a Pydantic model per capability. Constrain everything: string lengths, list lengths,
page sizes, enum patterns. If a capability has no options, use `EmptyOptions`.

```python
class WorkSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
    offset: int = Field(default=0, ge=0, le=10_000)
```

The registry calls `capability.input_model.model_validate()` before `execute()`, so the model is
the gate at every boundary (HTTP and MCP both). Reference implementation:
`src/pergamon/providers/crossref.py`.

## 4. Implement the adapter

Subclass `SourceAdapter` (in `src/pergamon/providers/base.py`), set `provider_id`, and
implement `describe()` and `execute()`.

- Use `HttpGateway` with an explicit host allow-list constant (e.g. `CROSSREF_HOSTS =
  ("api.crossref.org",)`). Never build a URL from user-supplied host input.
- Multi-site adapters (WordPress, Socrata, CKAN, openFDA) must take `Settings` and read
  configured site aliases (`wordpress_sites`, `socrata_sites`, `ckan_sites`, …) — never accept
  arbitrary hosts.
- Return an `AdapterResult` with: normalized `data`, `source_urls` for provenance, optional
  `page`, and license/attribution overrides only when they differ from the provider default.
- Add shared `primitives` via `AdapterResult.primitives`, a mapper in
  `src/pergamon/primitive_mappers.py`, or the manifest `primitive` block. Use the 17 typed
  kinds in `src/pergamon/primitives.py`; the gateway supplies a generic entity fallback.
- Call `ensure_success()` on upstream non-2xx. Raise `ResourceNotFound` only when the upstream
  genuinely means "missing record" — otherwise let `UpstreamError` flow.
- `execute()` can cast `options` to the declared input model because the registry validated it.

## 5. Register it

Add the adapter to `build_adapters()` in `src/pergamon/providers/factory.py`. Pass `settings`
as the first argument only when the adapter needs it. Order does not matter; the catalog is
generated alphabetically by name. Declarative manifests are loaded automatically from
`src/pergamon/manifests/`; do not register them individually.

## 6. Test contract and parser

Use `httpx.MockTransport` (the `json_transport` fixture in `tests/conftest.py`). Cover:

- request path and the important query/body parameters;
- normalization of one representative real response;
- pagination behavior;
- invalid options → the input model rejects them;
- upstream 404 → `ResourceNotFound`; other upstream errors;
- provenance `source_urls` reflects the actual request.

Validate options through the real input model with the `call_adapter(adapter, capability_id,
options)` helper — same model the gateway uses. Follow an existing file's shape, e.g.
`tests/providers/test_crossref.py`. Manifests have `tests/test_manifest.py`. Place the test in
the thematic file (`scholarly.py`, `government.py`, `jobs.py`, `cms.py`, `opendata.py`,
`lifescience.py`, `registries.py`) unless the provider merits its own module.

## 7. Verify the answer with real records

Give each operation a live case via the manifest, `scripts/live_verify.py` or a case group.
Run `uv run python scripts/check_source.py <provider>` after generating the catalog.
Use `--live` for an authorized publisher check.
Check at least one specific published field and identifier against the source, alongside
the URL and attribution. Compare the result of `POST /v1/scrape` with `/v1/records`.
Exercise a second page or a returned detail where supported. Verify an honest absence
separately. Keep a dated receipt and report blocked or failed calls. Respect Retry-After.

## 8. Regenerate the catalog and commit

```bash
uv run python scripts/export_catalog.py
uv run python scripts/export_explorer.py
```

Commit the regenerated documentation, schemas, explorer assets and task cards alongside
the manifest or adapter and tests. Edit authored cards in `scripts/tasks.source.json`.
The generated `docs/assets/tasks.json` combines those cards and the manifests.

## Quality gate before done

```bash
uv run pytest tests/providers/test_<your>.py   # or the thematic file you extended
uv run ruff check src tests
uv run mypy src
```

All three must pass; the project runs `mypy` strict with the pydantic plugin.

## Anti-patterns

- Editing `docs/providers.md` by hand instead of running the exporter.
- Accepting an upstream URL, host, or "base_url" option in the input model.
- Casting every upstream failure to `ResourceNotFound` (it hides real outages as "missing").
- Adding a provider without a license string in `describe()` — the catalog renders it.
- Presenting a planned research entry (`research/data/provider_endpoint_plan.json`) as a
  working provider. Only `docs/providers.md` lists what executes.
