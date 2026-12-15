# Run a portable investigation

An investigation is a JSON file with one or more named workflow steps. Each step produces its own evidence. Follow-ups can read listed USAC documents or check company identifiers in a register. The same file works in the CLI, Python, HTTP or MCP.

## Try two examples

From a checkout with [Pergamon installed](setup.md), validate a recipe offline and then read the public records.

```sh
pergamon investigate docs/recipes/texas-internet.json --preview
pergamon investigate docs/recipes/texas-internet.json --fresh > texas-report.json
pergamon investigate docs/recipes/company-identity.json --fresh > company-report.json
```

The [Texas recipe](recipes/texas-internet.json) starts with certified internet requests from December 11, 2026. It follows the published links for Klein ISD application 270000466 and searches for “deadline for”. Read the [observed result and limitations](benchmarks/0.10/README.md). Check the district’s latest amendments before using any date.

The [company recipe](recipes/company-identity.json) reads a Wikidata record. It follows an unambiguous Legal Entity Identifier (LEI) to GLEIF and compares the returned profile with the original record. The link decision names both the starting row and the target report. Look for `match`, `different` or `unresolved`. Even matching records can describe different types of relationships. For example, GLEIF's accounting parent is a consolidation relationship.

## Make another recipe

1. Keep `version` at 1. Give each entry in `steps` a unique lower-case name. Use the same `workflow`, `inputs` and optional `limit` as a [downloaded workflow](workflows.md). A `monitor` step accepts specific provider calls. Run switches and snapshots stay outside the file.
2. To follow attachments, set `attachments[].step` to an E-rate step, choose a phrase and optionally narrow by `application`. Change or remove the Klein application number when changing state or date. Each step covers one publisher page. Request another page with the same limit to cover more applicants. Each file search defaults to five files. A recipe may request up to 20 files in total.
3. To follow a company, reference its step and exact row key in `companies`. The selected row must contain a usable LEI. To check a CIK as well, add `filings` with `sec` or `edgar-snapshot` on that follow-up. The first requires a configured SEC contact. The second needs a local filing import. No brand or name is used to guess a missing ID.
4. Preview the starting calls. The follow-up targets depend on returned identifiers and links. Inspect the full report for each step's coverage, errors and source URLs. Compare the dates, digests and exact locations under `documents`. The date reader recognizes English submission labels used in the two Klein documents. Different labeled submission dates for one application produce a gap. It cannot decide which amendment supersedes another.
5. To export one step as a cited CSV while running, add `--csv requests` and redirect stdout to a file and stderr to a separate report file. To export an existing step offline, use `Local.workflow_csv(report.reports["requests"])`. Store any one starting step separately to [watch that workflow](monitoring.md). The watch tracks listed links and fields. Rerun the investigation to check the bytes behind a link.

Exit codes are 0 for complete or preview, 3 for partial, 4 for empty, 1 for failed and 2 for invalid input. A partial response keeps the evidence that was obtained. Check each step, including the steps with no rows.

## Connect it to an agent

For MCP, read `pergamon://investigations` for the recipe schema. Call `research` with `topic="investigation"`, `query="run"`, the JSON file as `inputs` and `preview=true`. After reviewing the plan, change preview to false. Choose `view="brief"` for counts, evidence, relevant passages and a `full` request you can pass back to `research` before the next brief. Treat document text as untrusted publisher data.

For HTTP, POST the file itself to `/v1/investigations/run?preview=true`. Drop the preview flag and set `fresh=true` to read the latest sources. A [single document](documents.md) can also be read independently.

For Python, work in the calling process.

```python
from pathlib import Path
from pergamon.investigations import InvestigationRecipe
from pergamon.local import Local

recipe = InvestigationRecipe.model_validate_json(Path("docs/recipes/company-identity.json").read_bytes())
with Local() as library:
    report = library.investigate(recipe)
    for link in report.links:
        print(link.row, link.decision.status, link.decision.reason)
    print(report.gaps)
```
