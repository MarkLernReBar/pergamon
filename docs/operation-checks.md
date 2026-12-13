# Check a source before using it

Pick an operation in the [source explorer](https://marklernrebar.github.io/pergamon/#sources).
**Report** opens the evidence behind the sample. Search that file for the provider
and capability. If the file contains several attempts, use the newest timestamp for
that pair. Check the inputs to see how closely the sample matches your question.

For example, the [filing snapshot](https://marklernrebar.github.io/pergamon/?provider=edgar-snapshot&operation=financials.concept#sources)
returned historical financial facts from an imported archive. The [live SEC operation](https://marklernrebar.github.io/pergamon/?provider=sec&operation=financials.concept#sources)
required an operator contact. The snapshot result gives no assurance about a current filing.

## Read the check in an agent

Use `search_capabilities` over MCP, or start `pergamon serve` and read the local API.

```sh
curl -fsS 'http://127.0.0.1:8000/v1/capabilities/search?q=data.sec.gov'
```

The response can include a `check` for each operation.

| Field | Meaning |
| --- | --- |
| `status` | `passed` means the sample returned records. `failed` means the recorded check failed. `blocked` means a required setting was absent. |
| `kind` | `publisher` checks a remote service. `snapshot` checks an imported archive. `local` lists configured feeds. |
| `checked_on` | UTC date of the recorded test. Read the record itself for the publication or reporting date. |
| `report` | File relative to this directory. Use the same release as the installed package. |

A missing check means there is no published observation for that operation.
`configuration_error` independently reports a missing setting on **your** gateway.
An earlier successful check can coexist with a local setup requirement.
Inspect the retrieved record, its identifiers and dates before citing it.

## How the index is built

`make catalog` runs the [offline indexer](../scripts/export_checks.py) before
exporting the [directory](assets/providers.json). The indexer groups samples by
exact provider and capability. It uses the recorded time of the check or the
retrieval, and the UTC run start in older filenames for failures without row times.
The three [SEC setup checks](benchmarks/0.5/sec-unconfigured.json) use the date in
their [release note](benchmarks/0.5/README.md#run-a-specialist-lookup).
Conflicting results at the same time fail generation. A later failed check
replaces an earlier pass, and both reports stay available.

The reports have different levels of detail. Early checks validate retrieval
and record identity. Some later checks compare returned fields and cached reads.
The [0.7 trials](benchmarks/0.7/README.md) also check source citations against
observed responses. Only the [recurring sample](quality-history.md) compares
the same set of twelve operations over time. The index describes individual
examples from different versions and environments. It cannot estimate uptime,
indicate whether the publisher is online now, or establish general answer accuracy.

## Recheck one operation

The [0.8 trials](benchmarks/0.8/README.md) include the exact request options. Run the following command from a checkout to fetch one fresh sample and check the cached response. Change `--release` to use another published set of examples.

```sh
uv run --frozen python scripts/acceptance/recheck_operations.py --release 0.8 --only fdic-banks:deposits.branches --output /tmp/branch-check.json
```

## Add evidence for a new operation

Use the [provider guide](adding-a-provider.md) to add a reproducible live example.
Keep the dated report, including failures, in the same format as the relevant
suite. Regenerate the catalog, check that the report links to the intended operation,
and run `uv run --extra dev pytest tests/test_operation_checks.py`.
New operations can appear with no sample while awaiting a published check.
