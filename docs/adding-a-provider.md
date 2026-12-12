# Adding a provider

## 1. Confirm the source belongs

Use a public/keyless source or a legitimate free credential. Do not add a paid provider, a CAPTCHA bypass, a proxy-rotation path, or an adapter whose only route is a paywalled/private endpoint. Record the upstream terms and license; “public” is not a license.

## 2. Choose the implementation path

- **Declarative manifest** for a straightforward JSON REST API: add `src/pergamon/manifests/<id>.json`, then run `uv run python scripts/build_manifest_pack.py` only if you are editing the generator. The manifest defines input schema, request templates, response projection, pagination, optional auth, cache TTL/timeout, and primitive mapping. `src/pergamon/manifest.py` validates it and creates the adapter.
- **Hand-written `SourceAdapter`** for HTML, multi-step, non-JSON, or complex normalization. Follow the steps below.

## 3. Define the input contract first

Create a Pydantic model for each capability. Constrain strings, list lengths, page sizes, and enum values. If a capability has no options, use `EmptyOptions`.

```python
class WorkSearchOptions(BaseModel):
    query: str = Field(min_length=1, max_length=500)
    limit: int = Field(default=20, ge=1, le=100)
```

## 4. Implement the adapter

Subclass `SourceAdapter`, define `provider_id`, and implement `describe()` and `execute()`. The registry calls `capability.input_model.model_validate()` before `execute()`, so `execute()` can cast to the declared model.

Use `HttpGateway` with an explicit host allow-list. Do not construct an arbitrary user-supplied URL. Return an `AdapterResult` with:

- normalized `data`;
- optional `primitives` using the shared model in `src/pergamon/primitives.py` (or register a mapper in `src/pergamon/primitive_mappers.py`).
- `source_urls` for provenance;
- optional `page` cursor/total;
- license and attribution when they differ from the provider default.

For upstream non-2xx responses, call `ensure_success()`. Convert a genuine missing record to `ResourceNotFound` only when that is the upstream's meaning.

## 5. Register it

Add the adapter to `build_adapters()` in `src/pergamon/providers/factory.py`. Manifests are loaded automatically from `src/pergamon/manifests/`; do not register them individually. If it needs settings, accept `Settings` in its constructor. Multi-site adapters must use configured aliases (for example `wordpress_sites`, `socrata_sites`, or `ckan_sites`) rather than accepting arbitrary hosts.

## 6. Test the contract and the parser

Use `httpx.MockTransport`. Test:

- request path and important query/body parameters;
- normalization of a representative response;
- pagination;
- invalid options;
- upstream 404/error behavior;
- provenance source URL.

The test helper `call_adapter(adapter, capability_id, options)` validates options through the same input model used by the gateway.

## 7. Verify the real upstream once

For a full regression, `make live-verify` runs every keyless capability against its real upstream and writes `docs/live-verification.json`. Add the new capability to `scripts/live_verify.py` so it is covered by that suite.

Run a single bounded request through `POST /v1/scrape`. Confirm the response shape and record the result in the commit or PR. Do not turn a flaky public endpoint into a retry loop.

## 8. Publish the example

Add the provider id to its category in `GROUPS` in `scripts/export_explorer.py`. The explorer takes its example from the live case. For a lookup that gets its id from an earlier call or the system clock, include a concrete public example in `examples()`. Check that it still returns a record.

List the provider in the relevant group in `docs/assets/tasks.json`. The first provider supplies the default example. Set `operation` to open a specific capability of that provider. Each group belongs to one category.

Run `make catalog` and commit `docs/providers.md`, `docs/openapi.json` and `docs/assets/providers.json`. Update the counts in the README and explorer when adding new operations. Run `make check` to validate the generated inputs through the records API.
