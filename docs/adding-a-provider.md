# Adding a provider

## 1. Confirm the source belongs

Use a public/keyless source or a legitimate free credential. Do not add a paid provider, a CAPTCHA bypass, a proxy-rotation path, or an adapter whose only route is a paywalled/private endpoint. Record the upstream terms and license; “public” is not a license.

## 2. Choose the implementation path

- **Declarative manifest** for a straightforward JSON REST API: add `src/pergamon/manifests/<id>.json` (with an optional `publication` block, step 8), then run `uv run python scripts/build_manifest_pack.py` only if you are editing the generator. The manifest defines input schema, request templates, response projection, pagination, optional auth, cache TTL/timeout, and primitive mapping. `src/pergamon/manifest.py` validates it and creates the adapter.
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

Some publishers post one file and no search API. For a CSV that fits in one response, use `load_csv_snapshot()` in `src/pergamon/providers/snapshots.py`. For a larger file, use `read_file()` or `read_pieces()` in `src/pergamon/providers/bulk_files.py`. They read byte ranges, refuse a file that changes during the read, and stop early when you have what you need. Parse in `asyncio.to_thread()`, keep small records with `Memory`, and return the file's date with each answer.

For manifest pagination, set `response.next_path` to the path of a publisher cursor. When a publisher returns one-based page numbers and a page count, use `"next_path": {"current": "page", "count": "page_count"}` as in [Openverse](../src/pergamon/manifests/openverse.json). Both paths must resolve to integers. The adapter emits the next page only while the current page is below the count.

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

Step 9 runs the same checks for one provider. Run a single bounded request through `POST /v1/scrape`. Confirm the response shape and record the result in the commit or PR. Do not turn a flaky public endpoint into a retry loop.

## 8. Publish the example

### A keyless manifest

Add a `publication` block to the manifest. It is the only file you change.

```json
"publication": {
  "task": "packages",
  "examples": [
    {"capability": "crates.search", "options": {"query": "serde", "limit": 2}},
    {"capability": "crates.get", "options": {"crate": "serde"}}
  ]
}
```

- `task` is the id of an existing card in `scripts/tasks.source.json`. The provider is listed after the card's current providers, so the default example and the explorer category stay those of the first provider.
- `examples` has exactly one entry per capability. Each must satisfy that capability's input schema and use a concrete value a reader can run.
- A manifest with `auth` cannot publish itself. It needs `AUTH_CASES` and a hand-written entry.

The build derives the rest. Each example becomes a live case in `scripts/live_verify.py` and the explorer example. The explorer category is the category of the card's first provider. The manifest fails to load when an example is invalid, misses a capability or names an unknown one. `make catalog` fails when the task does not exist, the provider id already has a category or card, or an example would replace an existing case.

Run `make catalog` and commit `docs/providers.md`, `docs/openapi.json`, `docs/assets/providers.json` and `docs/assets/tasks.json`. `make check` fails when a generated file is stale. Update the counts in the README and explorer when adding new operations.

### An adapter

Add the provider id to its category in `src/pergamon/data/categories.json` (the shared taxonomy). `GROUPS` in `scripts/export_explorer.py` and the explorer category dropdown are derived from that file, and `scripts/export_explorer.py` writes `docs/categories.md` and `docs/assets/categories.json`. The explorer takes its example from the live case. For a lookup that gets its id from an earlier call or the system clock, include a concrete public example in `examples()`. Check that it still returns a record.

List the provider in the relevant card in `scripts/tasks.source.json`. `docs/assets/tasks.json` is generated from that file and the manifests, so do not edit it by hand. The first provider supplies the default example. Set `operation` to open a specific capability of that provider. Each card belongs to one category.

Use `terms` for literal searches. The optional `subjects` string lists the words that can suggest this card when no literal search matches a longer question. Choose nouns that identify the job, such as “patent” or “applicant”. A location, date or output field alone can point at an unrelated job. If you omit `subjects`, the finder uses words from the title. Try a natural question and inspect the operation and inputs it opens.

Run `make catalog` and commit `docs/providers.md`, `docs/openapi.json`, `docs/assets/providers.json` and `docs/assets/tasks.json`. Update the counts in the README and explorer when adding new operations. Run `make check` to validate the generated inputs through the records API.

## 9. Check the contribution

Once the provider is registered, check it before you open the pull request.

```sh
uv run python scripts/check_source.py <provider>          # offline, no network
uv run python scripts/check_source.py <provider> --live   # also one real request per operation
```

The offline pass reads the registry, manifests, primitive mappers, live cases and explorer examples the project ships. For the one provider you name it checks that:

- the descriptor records a license, an attribution and an https homepage;
- every operation has a bounded input schema (an unbounded string, list or number is a warning) and a published example that the registry accepts;
- every operation has explicit primitives, from a manifest `primitive` block, the adapter, or a mapper in `src/pergamon/mappers_*.py`. The generic `Entity` fallback is an error;
- every operation is covered by a `Case` in `scripts/live_verify.py` or `scripts/cases/`, or by `AUTH_CASES`, and no case, example or mapper points at an operation that does not exist;
- a credential is reported as `provider_not_configured` and listed in `.env.example` and `AUTH_CASES`;
- the provider has a category (in `src/pergamon/data/categories.json`, or inherited from the task named by its manifest `publication`) and is listed in a task card in the generated `docs/assets/tasks.json`.

`--live` sends each operation's published example through the gateway to the real upstream once, using the configured gateway retry policy. It reuses the `live_verify.py` checks (non-empty data, 2xx upstream status, provenance, typed records, cache and `/v1/plan` agreement) and adds three more: records that came from the generic fallback or have a blank id or title, source URLs that are not https or carry a credential-like parameter, and a missing license or attribution in the provenance. The report shows the first record id and title, the source URL and the attribution, which is what the pull request needs. It writes nothing to disk.

A failed check exits 1 and names the file to change. A 429 or an upstream error is a failure: leave that operation unverified and say so in the pull request. An operation that needs a credential you do not have is reported as `unverified` and exits 1. `--strict` fails on warnings too, and `--json` prints the report as JSON.

This command does not replace `make check`, the mocked provider tests or `make live-verify`.
