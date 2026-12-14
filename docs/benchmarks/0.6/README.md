# Pergamon 0.6 evidence

Agents using the installed gateway selected **100 correct records** from a
limited set of providers. The built-in question interpreter answered **59 of
the same 100 questions on its first attempt**. These were separate trials on
different development builds. The scores cannot isolate the effect of adding
an agent. The recorded calls show how agents turned clues into search terms,
inspected the results and picked specific records.

[Explore the 140 cases](https://marklernrebar.github.io/pergamon/results.html?release=0.6) ·
[Try a workflow](https://marklernrebar.github.io/pergamon/workflows.html) ·
[Inspect the registry](../../providers.md)

## What the agents did

Ten separate Claude Sonnet 5.5 sessions received the text of the
[holdout questions](../../../scripts/acceptance/holdout/questions.json) and
[controls](../../../scripts/acceptance/holdout/controls.json). Each session had
ten research prompts in one subject area and four interleaved controls. The
prompts had neutral slot numbers. The assignment prohibited access to the
answer key, previous results, project source, other sessions and outside search.
The sessions ran after the original standalone evaluation. They were separate
from the question writers and had no access to that run's results.

Each agent could use local CLI discovery, inspect input schemas and read
registered public records. A recording wrapper sent one structured call at a
time to the installed gateway's `/v1/records` route, with up to 20 records per
read and at most 20 reads per prompt. It limited the providers available to
the exercise. No agent used the question interpreter. Each answer had to name
one read and one returned record ID. The other possible decisions were
`clarify`, `unsupported` and `miss`.

- **100 of 100 research prompts.** The selected IDs agreed with all 100
  independently [witnessed records](../../../scripts/acceptance/holdout/proof.json).
  All 312 field checks passed on that record and its source matched the expected
  host. The recorder checked URLs against actual successful responses. Each
  successful selection had a distinct response hash. The 135 reads produced
  140 outbound requests across the research prompts. Eighty-five prompts took
  one read each.
- **35 of 40 controls.** The agents missed three questions about annual
  reports, one about an unlabeled charity number and one about an app rating
  without a storefront. The charity question triggered two publisher requests
  intercepted by the harness. The app lookup was outside the enabled provider
  set and stopped before a publisher request. All three attempted reads count
  against the decisions. No control reached a publisher.
- **Scope.** This measures the ability to select one supported record.
  We did not grade a written interpretation, rank unrelated tools or measure model
  usage and cost. The agents could use knowledge of the subject. New subjects,
  other models, different budgets and changing publishers may yield different
  results. The agents missed the target of 38 correct controls with no
  outbound attempts. This was a single-engine trial.

The [recorded selections](agent-records.json) include the question, selected
call, record ID, checked fields, source URLs, attribution, time, read counts
and missed decisions. Long summary fields show only the matched excerpts.
Hashes record the trial inputs and captured responses. They cannot reproduce
unpublished raw bodies or establish origin on their own. The [verifier](../../../scripts/acceptance/verify_selections.py)
checks the public evidence offline. With `--live` it fetches the selected
calls anew and checks the returned records and publisher URLs. This repeats
the retrieval, not the agent's reasoning.

```sh
uv run --frozen python scripts/acceptance/verify_selections.py
uv run --frozen python scripts/acceptance/verify_selections.py --live holdout-companies-04 holdout-banking-03
```

## Standalone question mode

Three panels used different public record IDs. Each had ten questions in
each of ten domains, 20 ambiguous prompts and 20 unsupported requests.
The writers obtained the target records through structured calls. They did
not use the question interpreter to pick successful cases. The first panel
used 0.5.0 before the workflow changes. The other two first runs tested
0.6 development builds. Replays follow fixes made with knowledge of the misses.
A live replay also depends on current upstream responses.

| Panel and run | Answers / 100 | Controls / 40 | Blocked publisher attempts | Correct cached repeats |
| --- | ---: | ---: | ---: | ---: |
| A · [first, 0.5.0](subjects-first.json) | 38 | 22 | 9 | 38/38 |
| A · [first replay](subjects-replay.json) | 89 | 40 | 0 | 89/89 |
| A · [second replay](subjects-final.json) | 96 | 40 | 0 | 96/96 |
| B · [first](unseen-first.json) | 62 | 20 | 19 | 62/62 |
| B · [replay](unseen-replay.json) | 98 | 38 | 1 | 98/98 |
| C · [first](holdout-first.json) | 59 | 30 | 5 | 59/59 |
| C · [first replay](holdout-replay.json) | 78 | 36 | 1 | 78/78 |
| C · [second replay](holdout-final.json) | 85 | 36 | 1 | 85/85 |

No first attempt met the target. It requires 90 answers, 38 correct controls,
zero publisher attempts on controls, no invalid citations and consistent
cached repeats. Only the second replay of A met every threshold. No run
recorded a citation to an unobserved URL. A real URL can still refer to
the wrong subject. A clarification earns no credit on a research question.

The last C replay answered the 60 questions about company, banking, nonprofit,
place, economic and transport records. It still missed two academic questions,
three cultural works, six packages and four media questions. Some required
identifying an unnamed subject from clues. Several returned plausible
candidates without enough evidence to select one. In B and C, the writers
classified broad requests for remote jobs as requiring clarification. The
gateway can search a public remote-jobs feed without a role. The harness
intercepted the attempt in each replay. We retained both original judgments.

Use `open`, `unseen` and `holdout` for panels A, B and C. This command starts a
temporary local gateway and contacts publishers for the research questions.
The optional token counter measures response text, excluding agent usage.
A run below the thresholds exits 1 after writing the results.

```sh
uv run --frozen --with tiktoken==0.14.0 python scripts/acceptance/questions.py \
  --suite scripts/acceptance/holdout --warm --tokens --output results.json
```

## Identity matching

Each set has 50 same-entity and 50 different-entity synthetic pairs.
Unresolved true matches count as misses. Unresolved different pairs
are non-merges. The target is at least 98% precision and zero false merges.

| Pairs | True matches | False merges | Missed matches | Precision | Recall |
| --- | ---: | ---: | ---: | ---: | ---: |
| [A, first](identity-first.json) | 41 | 1 | 9 | 97.6% | 82% |
| [A, replay](identity-replay.json) | 48 | 1 | 2 | 98.0% | 96% |
| [A, corrected identifiers](identity-corrected.json) | 48 | 0 | 2 | 100% | 96% |
| [B](unseen-identity.json) | 45 | 0 | 5 | 100% | 90% |
| [C](holdout-identity.json) | 49 | 0 | 1 | 100% | 98% |

The [identifier errata](../../../scripts/acceptance/open/identifier-corrections.json)
document generator collisions, including two organizations assigned the same
registration number despite a different-entity label. The separate correction
changes only the specified identifiers after the first score. The original
fixture and scores remain available. Panel A's original replay falls below
98% before rounding. B and C provide independent evidence on synthetic data.

```sh
uv run --frozen python scripts/acceptance/identities.py --suite scripts/acceptance/holdout --output pairs.json
```

## Workflows and operations

[Eight workflow checks](workflows.json) produced 23 rows. The harness
verified the selected facts, compared field sources in each exported CSV
row, then bypassed caches for refresh. All 23 rows were unchanged. Preview
and export made no publisher requests. The initial runs used 16 source calls
and 17 network requests. Two source calls read [imported filings](../../public-filings.md)
locally. The import verifies a dated archive. Direct SEC access remains
unverified in this trial.

The [excerpts](../../assets/workflow-results.json) preserve a subset of each
row's cited fields. Reproduce the examples after importing CIK 320193 and
setting `PERGAMON_FILINGS_DIR` as described in the filings guide.

```sh
uv run --frozen python scripts/acceptance/recipes.py --output workflows.json --examples examples.json
```

[All seven additions](operations.json) returned records and passed fresh
and cached checks. They cover GLEIF accounting parents, active French legal
entities with a local establishment, published UK procurement contacts,
regional trending searches, completed Seattle fleet sales and two historical
commercial archive operations. See the [task guide](../../assets/coverage.json)
for the scope and the fields each source can establish.

Start `uv run --frozen pergamon serve` and run the following in another terminal.

```sh
uv run --frozen python scripts/acceptance/additions.py --group workflows --output operations.json
```

The separate [publisher comparison](../../quality-history.md) combines three
observed runs of twelve operations. They all passed, so all tied on pass rate.
The [discovery checks](../../routing-evaluation.json) measure the first three
suggestions, with 231 hits on 236 supported prompts and abstention on all 21
unsupported prompts. Neither measure proves answer quality on other tasks.

Run the [evidence checks](../../../tests/test_workflow_evidence.py) offline
with `uv run --extra dev pytest tests/test_workflow_evidence.py`. To compare
engines under an identical agent and budget, see the [paired evaluation](../../comparison.md).
No comparative cost or accuracy advantage was measured here.
