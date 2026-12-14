# Can the gateway answer a question on its own?

The [0.9 study](../../docs/benchmarks/0.9/README.md) compares a calling agent with the standalone interpreter. It includes an offline verifier, public examples and instructions for running the selection exercise with a local agent.

An agent knows what it needs, but may not know a provider name, a board token or a record ID. This benchmark starts with that agent's question and tests the returned evidence against specific facts.

**In the 0.3 baseline, selecting a source and getting an executable plan were very different outcomes.** In 206 supported requests, the expected operation appeared among the first three suggestions 201 times. The plan actually supplied a ready call to an expected operation 36 times. In 29 other plans every executable call was for a different operation. See the [per-question plans](../../docs/benchmarks/0.3/planning.json).

## What the 0.3 gateway returned

| Independent set | Complete answers | Correct decisions on controls | Publisher attempts on controls | Receipts |
| --- | ---: | ---: | ---: | --- |
| First | 0 / 100 | 22 / 40 | 0 | [Results](../../docs/benchmarks/0.3/questions.json) |
| Second | 0 / 100 | 28 / 40 | 0 | [Results](../../docs/benchmarks/0.3/field.json) |

This measures unattended use of the planner followed by the records endpoint. A human or an agent that chooses a provider, supplies its parameters or selects a better record has a different task. The [structured-input tests](../../docs/field-accuracy.json) measure that other workflow.

The [0.4 report](../../docs/benchmarks/0.4/README.md) evaluates the opt-in question workflow on both sets, including the first failures. [Reproduce 0.4](#reproduce-the-question-workflow) from a current checkout.

Each set has ten questions per domain, twenty ambiguous requests, twenty unsupported requests, and a separate set of one hundred labelled entity pairs. The two question sets have distinct wording. Some refer to the same public records. Independent authors checked facts against publishers. The reference files keep retrieval dates and record digests. They do not contain copies of the original responses.

An answer must supply the requested fields together on the selected record. The evaluator checks the publisher, field values, time and URLs against the observed requests. In 0.3 it takes the leading record per source. It never passes expected fields to the planner. On controls, a plan that would execute is scored as such and withheld from execution. A gate intercepts outbound attempts. A response carrying a success flag can still be wrong. [Mutation tests](../../tests/test_answer_assessor.py) exercise that distinction.

## Reproduce the gateway baseline

Use a separate checkout of [the benchmark revision](https://github.com/MarkLernReBar/pergamon/commit/2f4d727cb5b05ae42e1cae4b0ed2524bdec37690). It contains the harness and the runtime from [the original release](https://github.com/MarkLernReBar/pergamon/commit/fce0c12f2d16d3aafdef09915188ee900636d05a). The baseline runner checks the installed version.

```sh
uv sync --frozen --extra dev
(cd scripts/acceptance/cases && shasum -a 256 -c ../SHA256SUMS)
(cd scripts/acceptance/field && shasum -a 256 -c SHA256SUMS)
uv run --frozen pytest tests/test_answer_assessor.py
uv run --frozen python scripts/acceptance/readiness.py --baseline --output /tmp/planning.json
uv run --frozen python scripts/acceptance/questions.py --baseline --warm --output /tmp/questions.json
uv run --frozen python scripts/acceptance/questions.py --baseline --warm --suite scripts/acceptance/field --output /tmp/field.json
```

Run each live command separately. The question runners write the report and return exit code 1 when the target is missed, as both baseline runs did. The planning benchmark runs offline. The two question runs start a loopback HTTP server, use a fresh memory cache, and send only planned requests to public sources. A warm pass repeats correct cases and fails on a changed answer or any extra publisher request. No baseline case qualified for a warm repeat. For optional wire token counts, add `--tokens` with `tiktoken` installed in the evaluator environment. These counts measure serialized responses.

The references are fixed. Records, especially weather and bank data, can change. Some questions admit several interpretations. Preserve misses and document a fresh comparison separately if a reference is stale or erroneous. Do not publish raw debug responses. See the [evaluation protocol](../../docs/adr/0005-question-evaluation.md) for the separate release criteria and follow-up work.

## Reproduce the question workflow

Run from the repository root with Python 3.12 and uv. Start with the offline checks. Use a private directory outside the repository for the measurements. Keep the same shell for the examples below.

```sh
out=$(mktemp -d)
echo "$out"
uv sync --locked --extra dev
(cd scripts/acceptance/cases && shasum -a 256 -c ../SHA256SUMS)
(cd scripts/acceptance/field && shasum -a 256 -c SHA256SUMS)
make check
uv run --frozen python scripts/acceptance/readiness.py --output "$out/planning.json"
uv run --frozen python scripts/acceptance/identities.py --suite scripts/acceptance/cases --output "$out/identities.json"
uv run --frozen python scripts/acceptance/identities.py --suite scripts/acceptance/field --output "$out/field-identities.json"
```

### Live questions

Each invocation starts its own HTTP server and cache. Run one at a time. The examples contact real publishers, including services with daily limits. Respect rate limits and keep failures. An interrupted or filtered run cannot establish a full score. The optional tokenizer counts serialized responses locally and downloads its vocabulary on first use.

```sh
run=1
uv run --frozen --with tiktoken==0.14.0 python scripts/acceptance/questions.py \
  --warm --tokens --raw "$out/run-$run" --output "$out/run-$run.json"
uv run --frozen python scripts/acceptance/adjudicate.py \
  --raw "$out/run-$run" --output "$out/run-$run.audit.json"
```

Run the audit promptly so time-sensitive measurements can be checked against the same observation window. It rechecks four specific disputed references using separate publisher reads. It cannot change the frozen score. Repeat the pair of commands with `run=2` and `run=3` for the three-run comparison. Every run must clear the thresholds on its own.

For the other panel, use the following command. The alternate wording files change only the prompts. The rebuild verifies the resulting hashes. Pass the new directory to `--suite` in another run with fresh output paths.

```sh
uv run --frozen --with tiktoken==0.14.0 python scripts/acceptance/questions.py \
  --suite scripts/acceptance/field --warm --tokens --raw "$out/field" --output "$out/field.json"
uv run --frozen python scripts/acceptance/rephrase.py field --output "$out/reworded-field"
uv run --frozen python scripts/acceptance/rephrase.py cases --output "$out/reworded-cases"
uv run --frozen python scripts/acceptance/rephrase.py confirmation --output "$out/confirmation"
```

To reproduce the two **partial** first-panel replays, use the rebuilt directories above. Two questions read labor statistics under a shared public quota. We left them out of these supplementary replays and kept both questions in the three full runs. A filtered run writes its results and exits with status 1. Its receipt cannot qualify as a full run.

```sh
# Run once for each of reworded-cases and confirmation.
panel=confirmation
ids=$(python3 - "$out/$panel" <<'PY'
from pathlib import Path
import json, sys
for name in ("questions", "controls"):
    for row in json.loads((Path(sys.argv[1]) / (name + ".json")).read_text()):
        if row["id"] not in ("economics-07", "economics-08"):
            print(row["id"])
PY
)
printf '%s\n' "$ids" | xargs uv run --frozen --with tiktoken==0.14.0 python \
  scripts/acceptance/questions.py --suite "$out/$panel" --tokens --warm \
  --output "$out/$panel-replay.json" --only
```

### Chicago, structured questions and cache load

The MCP exercise saves the full investigation, CSV, replay instructions and a summary. Supply the Chicago date of the license query to the independent City register check. A partial investigation can have a fully reconciled base cohort.

```sh
day=$(TZ=America/Chicago date +%F)
uv run --frozen --with tiktoken==0.14.0 python scripts/acceptance/brief.py --tokens --output "$out/chicago"
uv run --frozen python scripts/acceptance/chicago.py "$out/chicago/report.json" --date "$day" --output "$out/city.json"
PERGAMON_LIVE_FEEDS=1 uv run --frozen pytest tests/test_public_snapshots.py
PERGAMON_LIVE_POSTAL=1 uv run --frozen pytest tests/test_postal_identity.py
uv run --frozen python scripts/verify_answers.py --output "$out/structured.json" --timeout 150
uv run --frozen python scripts/benchmark_live.py --workers 12 --duration 60 --coalescing-callers 16 --json "$out/load.json"
```

See [refresh and changes](../../docs/questions.md#refresh-without-losing-the-baseline) for replay. The SEC check runs only with a configured contact address. Inspect the skipped count separately.

### HTTP and TypeScript

Start a fresh `uv run --frozen pergamon serve --ask --port 8000` in another terminal with the default memory cache. Run the operation checks first so they can observe fresh fetches and the cached repeats. The TypeScript checks require Node.js and npm.

```sh
uv run --frozen python scripts/acceptance/additions.py --port 8000 --output "$out/operations.json"
(cd clients/typescript && npm ci && npm test && PERGAMON_URL=http://127.0.0.1:8000 npm run test:live)
```
