# From a question to a cited file

Use `pergamon agent` for a question you want to turn into a table. It runs locally with the [normal installation](setup.md). The same request works in Python and through the compact MCP server.

For a specific fact, check the [requested fields and their evidence](agent-evidence.md). You can preview linked reads, narrow an answer to one record and resume with a passage from an authorized reader.

## Try the Texas example

```sh
task='Which Texas schools and libraries requested internet service for FY 2027 from Dec 8 to 14, 2026?'
pergamon agent "$task" --max-pages 2
```

You can include `--csv buyers.csv` and `--session-dir DIR` in this preview. The returned `run_argv` preserves both options without creating either path. The preview interprets the question, validates inputs and shows the starting calls and conditional steps. It makes no publisher requests. If dates or identifiers are missing, supply them with `--inputs` as a JSON object. With a ready preview, check the scope and use its `run_argv` or choose where to keep the evidence.

```sh
export PERGAMON_SESSION_DIR="$HOME/.local/share/pergamon/texas"
pergamon agent "$task" --run --max-pages 2 --csv buyers.csv
```

The JSON receipt includes the session ID, evidence path, file path, row count and the first five answers. The `result.erate_totals` object covers all collected pages. It separates observed costs from the count of records without usable costs. The CSV keeps one row per Form 470 application. Each row links to its filing, prior funding records and bid documents. Group by billed entity number if you need distinct organizations. A blank cost means the table has no usable linked cost for that application. Check the flags before adding up costs. The allowable contract date concerns signing. Read the [solicitation and amendments](documents.md) to establish a proposal deadline.

A partial result can still produce a usable file. In the [saved Texas example](assets/fieldwork.json) all 30 applications were observed, with prior funding for 28. The two missing matches stay visible. The 56 earlier funding records report FY 2026 pre-discount costs. They cannot establish future bid values. Live results can change.

Check `status` and the file receipt separately. The CLI exits 0 for a preview or complete result, 3 for partial coverage, 4 for an empty result, 2 for invalid input and 1 for a blocked plan or failed operation. A CSV destination must be new. No CSV is produced without rows.

## Resume without repeating the search

Use the ID from `session` or start with the returned `reopen_argv`. The following reads work offline with the same directory.

```sh
pergamon agent --session "$id" --page 2
pergamon agent --session "$id" --part detail --key form470:270007901
pergamon agent --session "$id" --part report
pergamon agent --session "$id" --part table > compact.csv
pergamon agent --session "$id" --csv another-copy.csv
```

Use a key from `result.rows`. Detail includes the original linked rows and sources. For any field, follow its zero-based `source` into that detail's own `sources`, then check `record_id`, `path` and the provenance URLs. Use `--part csv` for raw CSV on stdout. Other workflows retain the full cited CSV format, so a company answer can have several supporting CSV rows.

Two operations can make new publisher requests. Both preview unless you include `--run`.

```sh
pergamon agent --session "$id" --part continue --run --max-pages 1
pergamon agent --session "$id" --part refresh --run --max-pages 2
```

For a saved result with another publisher page, `continue_argv` contains the exact live command. Continue uses the next confirmed publisher window. Refresh starts again from the original request with fresh reads. Both return a new ID and leave the old evidence intact. Refresh reports added, changed, unchanged, removed and unobserved row keys, including supporting rows. Read the comparison again with `--part changes` on the new ID. Missing rows outside a complete, exhaustive view remain unobserved. A failed later page leaves earlier successful pages available.

`--limit` sets records per starting source (default 20, or 3 for [business prospects](prospecting.md)). `--max-pages` bounds publisher windows per invocation (default one). Each window may require several requests for linked evidence. Automatic continuation uses verified paging for E-Rate, market, spending, licenses and Chicago prospect events. Check coverage and source errors even when there is no next action. Local answer pages contain up to five subjects and consume no publisher budget.

## MCP and Python

For MCP, call `research` with these arguments.

```json
{
  "topic": "agent",
  "query": "Which Texas schools and libraries requested internet service for FY 2027 from Dec 8 to 14, 2026?",
  "max_pages": 2
}
```

Pass the returned `run` object to `research` after checking the preview. Use `citation` for the first answer, or replace `inputs.key` with another returned key. Pass `next_page` for local paging and `table` for a compact CSV of every row, with one source link and read time each. `export` returns the audit CSV. It cites every field, so a long list can exceed a chat client’s size limit. Clients with resource support can fetch `csv_uri` directly. Only `next_search` and `refresh` request more publisher data. The refresh action requests up to the saved number of windows. Set `preview=true` to inspect either action first.

For a saved session, call `research` with `topic="session"`, `query` set to its ID and `inputs={"part":"show","page":1}`. Other parts are `detail`, `table`, `csv`, `report`, `changes`, `continue` and `refresh`. Omit `view` on these topics. Existing `view="brief"` results still have their own [single-slot lifetime](mcp.md#start-with-a-small-response).

```python
from pergamon.local import Local

with Local() as client:
    preview = client.agent({
        "query": "Who is the direct accounting parent of GitHub (LEI 6354003LMZZAKOPXLX69)?"
    })
    if preview.run:
        result = client.agent(preview.run)
        if result.result and result.citation:
            print(result.result.rows[0].facts)
            print(client.agent(result.citation).detail)
```

`AsyncLocal` takes the same arguments with `await client.agent(...)`. For a single record or a lower-level operation, use `plan`. Its `handoff` can include the installed guide, a CLI argument list and an equivalent MCP preview. `search` and `search_capabilities` label matching workflow plans with `kind="workflow"`. Select `--capabilities-only` or `capabilities_only=true` for just provider operations.

## Where the evidence lives

By default, Python and MCP keep multiple reports in memory until the client closes. A CLI run without a directory has no session after exit. To persist and reopen, use `--session-dir` or set `PERGAMON_SESSION_DIR` in the process launching Pergamon. MCP clients cannot choose file paths. Keep the directory private, outside source control. Each saved JSON file includes queries, records and sources. Anyone with directory access can read it. Treat the ID as private within a shared workspace. There is no hosted storage, automatic cleanup or background polling. Retain original files while using refresh comparisons.
