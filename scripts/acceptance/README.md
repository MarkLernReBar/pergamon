# Can the gateway answer a question on its own?

An agent knows what it needs, but may not know a provider name, a board token or a record ID. This benchmark starts with that agent's question and tests the returned evidence against specific facts.

**In the 0.3 baseline, selecting a source and getting an executable plan were very different outcomes.** In 206 supported requests, the expected operation appeared among the first three suggestions 201 times. The plan actually supplied a ready call to an expected operation 36 times. In 29 other plans every executable call was for a different operation. See the [per-question plans](../../docs/benchmarks/0.3/planning.json).

## What the 0.3 gateway returned

| Independent set | Complete answers | Correct decisions on controls | Publisher attempts on controls | Receipts |
| --- | ---: | ---: | ---: | --- |
| First | 0 / 100 | 22 / 40 | 0 | [Results](../../docs/benchmarks/0.3/questions.json) |
| Second | 0 / 100 | 28 / 40 | 0 | [Results](../../docs/benchmarks/0.3/field.json) |

This measures unattended use of the planner followed by the records endpoint. A human or an agent that chooses a provider, supplies its parameters or selects a better record has a different task. The [structured-input tests](../../docs/field-accuracy.json) measure that other workflow.

Each set has ten questions per domain, twenty ambiguous requests, twenty unsupported requests, and a separate set of one hundred labelled entity pairs. The two question sets have distinct wording. Some refer to the same public records. Independent authors checked facts against publishers. The reference files keep retrieval dates and record digests. They do not contain copies of the original responses.

An answer must supply the requested fields together on the selected record. The evaluator checks the publisher, field values, time and URLs against the observed requests. In 0.3 it takes the leading record per source. It never passes expected fields to the planner. On controls, a plan that would execute is scored as such and withheld from execution. A gate intercepts outbound attempts. A response carrying a success flag can still be wrong. [Mutation tests](../../tests/test_answer_assessor.py) exercise that distinction.

## Reproduce the gateway baseline

At this benchmark commit the package is still 0.3.0. From a later checkout, run the same scripts with the Python environment of [the original release](https://github.com/MarkLernReBar/pergamon/commit/fce0c12f2d16d3aafdef09915188ee900636d05a).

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
