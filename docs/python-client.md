# Python client

`pergamon.client` supports [named workflows](workflows.md) and natural-language questions.

Prefer no server at all? `pergamon.local` runs the same services inside your
process — see [Run in-process without a server](#run-in-process-without-a-server).

Use [Local.agent or AsyncLocal.agent](agent-sessions.md#mcp-and-python) to preview a question, collect a cited table and inspect a saved answer in Python.

[Preview a CSV of companies](prospecting.md) with `Local.prospects(path)` or `await client.prospects(path)` on an `AsyncLocal` instance. Pass `run=True` to check the rows and call `report.csv()` on the batch result.

## Run a named workflow

Start `pergamon serve` with its default settings. Both `Client` and `AsyncClient` support the same workflow methods.

```python
from pathlib import Path

from pergamon.client import Client

with Client() as client:
    hiring = next(item for item in client.list_workflows() if item.id == "hiring")
    plan = client.run_workflow(hiring.example.model_copy(update={"preview": True}))
    print(plan.coverage.possible_providers)
    report = client.run_workflow(hiring.example)
    print(report.status, report.coverage.limitations)
    if report.rows:
        Path("jobs.csv").write_text(client.workflow_csv(report), encoding="utf-8")
        Path("jobs.json").write_text(report.model_dump_json(), encoding="utf-8")
        follow_up = client.refresh_workflow(report)
        print(follow_up.status, follow_up.changes)
```

Pass a typed request or a dictionary containing `workflow` and `inputs`. Use `WorkflowReport.model_validate_json` from `pergamon.workflow_models` to load a previous report. CSV rendering stays local. For the asynchronous client, await the three methods that contact the gateway. The CSV method stays synchronous.

## Ask a question

The client uses the same `AskRequest` and `Report` contracts as `pergamon ask`. It uses the package's existing `httpx` dependency.

The server must run with question workflows enabled. Without that flag `/v1/ask`
does not exist and the client raises `AskUnavailable` telling you to restart it.

```bash
pergamon serve --ask          # or PERGAMON_ENABLE_ASK=true
```

## Ask a question

```python
from pergamon.client import Client

with Client("http://127.0.0.1:8000") as client:
    report = client.ask("Which charity holds EIN 13-1684331?", limit=10)
    if report.status in ("complete", "partial"):
        for row in report.rows:
            title = row.fields["title"]
            source = report.sources[title.source]
            print(title.value, source.provenance.source_urls[0])
```

`ask` returns a `Report` unchanged from the server. `status`, `coverage` and
`guidance` are whatever the server concluded, so `partial` keeps its limitations
and `unsupported` keeps its explanation rather than raising:

```python
report = client.ask("What is the airspeed velocity of an unladen swallow?")
assert report.status == "unsupported"   # report.rows is empty; report.guidance says why
```

Options map to `AskRequest`: `limit` (1-200 rows per window, server default when
omitted), `max_calls` (1-60 logical source calls, default 20) and `fresh=True` to
bypass the server's result cache. Invalid values raise `InvalidOptions` before
anything is sent; the server's own rejections raise `QuestionRejected`, which is
also an `InvalidOptions` and keeps the server's code and request id.

## Preview before fetching

```python
plan = client.preview("Which charity holds EIN 13-1684331?")
assert plan.status == "preview"
print(plan.calls[0].provider, plan.calls[0].options)   # propublica-nonprofits {'ein': '131684331'}
```

A preview contacts no publisher (`plan.sources` is empty). Use it to show which
lookup a question will cause.

## Refresh a saved report

A report carries a `snapshot` you can persist as JSON. Refreshing re-reads the
question and compares against that snapshot, so `changes` lists added, changed,
removed and unobserved rows:

```python
import json

from pergamon.questions import Report

saved = Report.model_validate(json.loads(open("report.json").read()))
refreshed = client.refresh(saved)
print(refreshed.status, refreshed.changes.changed, refreshed.changes.unchanged)
```

Refresh needs a baseline, so a `preview`, `clarify`, `unsupported` or `failed`
report raises `InvalidOptions` with that guidance. Refresh reuses the saved
question and limits exactly, because the server refuses a snapshot comparison
against a different query.

## Export a saved report to CSV

```python
text = client.csv(report)          # no request is made
open("report.csv", "w").write(text)
```

The export is rendered from the report you hold, using the same `csv_lines`
function as `pergamon ask --format csv`: one row per result, qualification
columns (`missing_evidence`, `conflicting_evidence`, `identity_links`) and
spreadsheet-safe cells. Reports with no rows raise `InvalidOptions`; read the
JSON report for the status and guidance instead.

## Async

```python
from pergamon.client import AsyncClient

async with AsyncClient("http://127.0.0.1:8000") as client:
    preview = await client.preview(question)
    report = await client.ask(question, limit=5)
    refreshed = await client.refresh(report)
    csv_text = client.csv(report)
```

Both clients accept `timeout`, a custom `transport` (useful with
`httpx.MockTransport` in tests) and `headers`.

## Errors

| Error | Meaning |
| --- | --- |
| `AskUnavailable` | The server answered but has no `/v1/ask`: start it with `pergamon serve --ask`. |
| `QuestionRejected` | HTTP 422 from the server; the question or limits were refused. |
| `InvalidOptions` | Raised locally (bad `limit`/`max_calls`, or refreshing without a snapshot). |
| `ClientError` | Unreachable server, non-JSON body, contract mismatch, or any other HTTP failure. Carries the server's code, request id and retryability in the message. |

All of them derive from `pergamon.errors.PergamonError`, so `except PergamonError`
covers the client surface.

## Test without a network

```python
import httpx
from pergamon.client import Client

with Client(transport=httpx.MockTransport(handler)) as client:
    report = client.ask("Which charity holds EIN 13-1684331?")
```

`tests/test_question_client.py` starts a temporary loopback `uvicorn` server on a
real app for the end-to-end path, and uses transports for the error paths.

## Run in-process without a server

`pergamon.local` builds the same provider registry, gateway, cache and research
service the server uses, inside your process. Nothing listens on a port, and the
methods return exactly the reports, citations and errors the `/v1` routes
produce. Use either class as a context manager so the shared provider stack
closes cleanly:

```python
from pathlib import Path

from pergamon.local import Local

with Local() as local:
    plan = local.plan("workflow hiring", inputs={"provider": "greenhouse", "board": "stripe"})
    assert plan.route == "workflow"
    hiring = next(item for item in local.list_workflows() if item.id == "hiring")
    preview = local.run_workflow(hiring.example.model_copy(update={"preview": True}))
    print(preview.coverage.possible_providers)
    report = local.run_workflow(hiring.example)
    follow_up = local.refresh_workflow(report)
    print(follow_up.status, follow_up.changes)
    Path("jobs.csv").write_text(local.workflow_csv(report), encoding="utf-8")
```

`AsyncLocal` is the asynchronous twin with the same methods as coroutines:

```python
from pergamon.local import AsyncLocal

async with AsyncLocal() as local:
    report = await local.run_workflow({"workflow": "hiring", "inputs": {"provider": "greenhouse", "board": "stripe"}})
```

Both sessions build one shared provider stack. `Local` runs that stack on a
dedicated event-loop thread, so its live methods (`read_records`,
`run_workflow`, `refresh_workflow`, `ask`, `preview`, `refresh`) block like
ordinary calls and re-raise the service's real errors.

Methods beyond the HTTP client:

- `plan(task, inputs=..., candidates=..., as_question=...)` routes a task,
  identifier or URL to calls or a workflow plan, entirely offline. Pass
  `as_question=True` for a local question interpretation without `--ask`.
- `read_records(calls, limit=...)` reads cited records for one or more validated
  `RecordCall` objects and returns `Evidence`.
- `list_workflows()` returns the same directory as `GET /v1/workflows`, offline.

`plan`, `list_workflows`, `csv` and `workflow_csv` never touch the network;
`preview` and a workflow request with `preview: True` report their calls without
contacting a publisher. Question workflows (`ask`, `preview`, `refresh`) require
`Settings(enable_ask=True)` and raise `AskUnavailable` with that guidance
otherwise:

```python
from pergamon.config import Settings
from pergamon.local import Local

with Local(settings=Settings(enable_ask=True)) as local:
    report = local.ask("Which charity holds EIN 13-1684331?")
```

Both classes accept `settings`, `transport` (useful with `httpx.MockTransport`
in tests) and `resolve_dns`. Errors are the service's own `PergamonError`
subclasses, so the table above applies without an HTTP layer in between.
