# 200 sales questions

Can an agent answer the questions a salesperson asks, in any industry? `questions.json` holds
ten questions for each of 20 industries, from trucking to nonprofits. It is a first draft.

```sh
uv run python scripts/acceptance/sales/ask_questions.py          # offline
uv run python scripts/acceptance/sales/ask_questions.py --live   # contacts each publisher
```

It reports three things, because one score would hide the weak spots.

| Measure | Meaning |
| --- | --- |
| Coverage | Whether Pergamon has a source. Each question is labeled full, partial or gap, with the reason |
| Finding | Whether a plain question returns a right source in the top three results |
| Live | Whether one example call returned the expected field from the publisher |

**A live pass shows that a value came back. It does not show that the value is right.** Accuracy
needs a person to compare answers with the original record. That step has not been done yet.

The labels, the questions and the search map were written by the same author, so the finding score
is likely higher than an outside set would give. `reworded.json` asks for the same facts in other
words. It was written before the map, by the same author, and is not an independent test.

The weekly [Sales checks](../../../.github/workflows/sales-checks.yml) job runs the live set.
