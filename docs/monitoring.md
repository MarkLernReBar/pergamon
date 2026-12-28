# Watch a recipe locally

Monitoring means running the same saved recipe again and seeing exactly what moved. The `watch` command keeps one private state file per recipe on this machine. The first run stores the full report as the baseline. Every later run fetches fresh evidence, compares it against that baseline and reports the exact old and new values with the citation for each side.

```sh
uv run --frozen pergamon plan "workflow paper" --inputs '{"doi":"10.1038/nature12373"}' --recipe > recipe.json
uv run --frozen pergamon watch recipe.json --state watch/paper.json
uv run --frozen pergamon watch recipe.json --state watch/paper.json --interval 3600
```

The recipe file is the portable request document that `pergamon workflow --recipe` already uses: `workflow`, `inputs` and an optional `limit`. Without `--interval` the command runs once, prints the result and exits. With `--interval SECONDS` it keeps polling while the command runs, comparing each fresh run against the stored state. Stop the command with `Ctrl+C`; polling continues only while it is invoked.

## What a comparison reports

Each poll prints one JSON line. A publisher error preserves the previous baseline even when some sources succeed, so recovery alone cannot create a new match. After such an error, other changes can repeat until a successful poll saves the new baseline. When a source answered only in part, the rows it did send are compared and stored. Rows and fields it left out stay with their old citation, and none is reported as removed.

- **Baseline.** The first run for a state file stores the report and says so. There is nothing to compare yet.
- **Added, changed, removed, unobserved.** Row keys sorted into the same conservative buckets a [refresh](agent-workflows.md) uses. A row missing from a bounded or incomplete window is *unobserved*, never removed; removal is claimed only when the checked scope is exhaustive.
- **Exact old and new values.** For every changed row, each moved field carries both values with its citation: provider, capability, record ID, field path, confidence, source URLs and retrieval time. Added rows report their new fields; removed rows report the old fields they had. The reason for each row is the list of fields that are new or changed, or `gaps`, `links` or `conflicts` when only those row attributes moved.
- **Attempted and confirmed.** `attempted_at` is when a run asked. `confirmed_at` moves only when every source answered whole. A run in which one source failed in part can store changes of the others, and then it stays. After a run with failed reads, no row is reported as removed. `baseline_partial` marks a baseline that began with a source missing.
- **Failures.** Every failed source call with its provider, capability and error reason, including runs that still returned rows.

## State handling

- One state file per recipe. Pointing a state file at a different recipe is refused; the stored hash must match.
- A failed run never replaces the baseline. The next successful comparison still measures against the last known-good report, and the failure is listed in its own result.
- State files are written atomically and kept private (`0600`). An interrupted run leaves the previous state intact. The file holds the full prior report, so evidence survives restarts without any server, database or online storage.
- Two runs can share a state file. If another run stored its result while one was still reading, the stored one stays and the late run says `preserved: true`. It still lists its changes, and the next run can list some of them again.
- Delete the state file to start a new baseline.

Compare two saved reports directly with the library when the CLI loop is not enough:

```python
from pathlib import Path
from pergamon.watch import compare_reports, watch_once

result = await watch_once(service, recipe, Path("watch/paper.json"))
diff = compare_reports(saved_report, fresh_report)  # pure, no state file
```

`compare_reports` needs two full reports of one recipe, both carrying a snapshot, and returns the row-level changes plus the exact field values. It raises `invalid_options` on mismatched recipes or a report without a snapshot.
