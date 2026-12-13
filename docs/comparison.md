# Compare two engines on the acceptance cases

`scripts/acceptance/compare_runs.py` scores two recorded agent runs against the existing 100 cases and 40 controls. It calls no provider, search service or model. Each engine's run is a JSON file recorded elsewhere. The script checks that the two runs are comparable, grades both with the existing `checks.py` operators, and reports every miss.

The expected values never leave the repository. A harness gives each engine the case question only. The scorer sees the final answer the agent produced.

## Run it

```sh
uv run --frozen python scripts/acceptance/compare_runs.py compare \
  engine-a.json engine-b.json --output comparison.json
```

The command prints a summary table and writes the per-case report. Exit code 2 means the runs are not comparable and nothing was scored. `--suite` selects another suite directory such as `scripts/acceptance/field`. `--only ID...` scores named cases and still requires both runs to contain every one of them.

To score Pergamon from an existing measured run, convert the `questions.py` receipts and the payloads it saved with `--raw`.

```sh
uv run --frozen python scripts/acceptance/questions.py --raw "$out/raw" --output "$out/run.json"
uv run --frozen python scripts/acceptance/compare_runs.py export \
  --receipts "$out/run.json" --raw "$out/raw" --meta meta.json --output pergamon.json
```

`meta.json` holds the `agent` and `budget` objects described below. The exporter keeps latency from the receipts. It marks tokens and cost `unmeasured`, because the receipts record gateway response size and no model usage. It exports the lead record of each answer row with the fields the gateway cited, and refuses receipts from a different suite. It then re-scores its own output and compares each case with the original receipt. Any disagreement is written to `notes` and the command exits 1. A gateway-only export has no agent, so it will not match an agent run. Record the agent run in the format below.

## Run file

```json
{
  "schema_version": 1,
  "engine": "engine-a",
  "agent": {"model": "model-name", "instructions_sha256": "<64 hex>"},
  "budget": {"max_turns": 12, "max_tool_calls": 20, "timeout_seconds": 120},
  "suite_sha256": "<64 hex>",
  "metering": {"latency_ms": "measured", "tokens": "measured", "cost_usd": "measured"},
  "attempts": [
    {
      "id": "transport-06",
      "question_sha256": "<64 hex>",
      "outcome": "answered",
      "error": null,
      "entities": [
        {
          "title": "Bern",
          "facts": {"latitude": 46.9488, "longitude": 7.4391},
          "source_urls": ["https://transport.opendata.ch/v1/locations?query=Bern"]
        }
      ],
      "latency_ms": 5210.4,
      "tokens": 18342,
      "cost_usd": 0.0412
    }
  ],
  "notes": []
}
```

The contract is the pydantic models in the script. Unknown keys are rejected.

- `engine` is a neutral label of up to 32 characters. The two runs must use different labels.
- `suite_sha256` is the digest `questions.py` writes: SHA-256 of `questions.json` followed by `controls.json`. `question_sha256` is the SHA-256 of each question text exactly as the suite stores it. Both must match the suite being scored, which proves each engine saw the same inputs.
- `outcome` is one of `answered`, `clarify`, `unsupported`, `incomplete`, `error`, `timeout` and `budget_exhausted`. Everything except the first three requires an `error` description. Failures stay in the report.
- An entity is one answer item. Each field it carries is a claim. The fields are `id`, `kind`, `title`, `url`, `identifiers`, `facts` and `source_urls`. `source_urls` are the publisher pages the agent relied on.

## What counts as a pass

A case passes when the outcome is `answered` and every expected record is matched by a distinct lead entity. The lead entities are the first as many as the case has expected records. Extra entities beyond that cannot supply an answer, which prevents a long list of guesses from winning.

The mapping from neutral answer to the existing grader is explicit.

| Existing rule in `checks.py` | Neutral run |
| --- | --- |
| `Expected.host` in the hosts of the record's source URLs | `source_urls` hostnames include the host |
| every `Check` on `title`, `url`, `facts.*`, `identifiers.*`, `id`, `kind` | the same operators on the entity's fields |
| citation must be a public https link | every `source_urls` entry and `url` must pass `public_link`, otherwise the case records `bad-citation` and fails |
| status must be `complete` | outcome must be `answered` |
| controls: expected `clarify` or `unsupported`, no results | the same outcome, with no entities |

The report lists the source URLs of each engine's lead entities next to every case so a reviewer can open them. The scorer cannot fetch the pages and does not prove they were observed. `questions.py` checks that for a gateway it runs. For any other engine, keep the harness's request log with the run.

## What makes two runs comparable

The command refuses to score when any of these differ or are missing.

- The `agent` object (model and instructions digest), the `budget` object, or `suite_sha256`.
- An attempt for any case in the selection, an attempt for an unknown case, or a repeated attempt.
- A `question_sha256` that does not match the suite question.
- Identical engine labels.

Both runs should be recorded by the same harness, so the budget fields are the limits the harness enforced.

## Cost, tokens and latency

Each metric declares one state for the whole run.

- `measured`: every attempt has a value. Latency cannot be 0, and a completed response (`answered`, `clarify` or `unsupported`) cannot have 0 tokens or 0 cost.
- `declared_zero`: every value is exactly 0. Use it only when the engine truly cost nothing, and say why in `notes`. Latency cannot be declared zero.
- `unmeasured`: every value is `null`. The report shows `unmeasured`, never a zero or a blank.

Totals, medians and 95th percentiles are computed over the compared cases, including failed attempts. The script gives no ratio or ranking. The reader sees each engine's state beside its number.

## Reading the report

`engines.<label>` holds cases and controls passed, outcome counts, the failure reasons for each missed case, metering and metrics. `agreement` counts cases both engines passed, each engine alone, and neither. `rows` has one entry per case with both engines' outcome, error text, reasons and source URLs.

The scorer measures final answers on 140 fixed prompts. It does not show how an agent behaves on a new question, and it cannot judge answers outside the checks. Publish a score only with both run files, the suite digest and the report. Never fill a competitor run from estimates. A missing run cannot be scored.
