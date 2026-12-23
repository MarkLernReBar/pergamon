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

## Results on December 23, 2026

| Measure | Result |
| --- | --- |
| Coverage | 120 full, 48 partial, 32 gaps |
| Finding | 157 of 168. The first 161 questions scored 84 before the fact map, with the same sources |
| Finding, reworded | 56 of 56. The first 48 scored 27 before the map |
| Live | 123 of 148 example calls |

What the live number hides:

- 20 calls ask FMCSA's fleet register, which refuses anonymous requests from every network tried.
  They need a free Socrata token or a local copy of the file, and have not run against live data.
- 26 calls find the right table and stop there. They do not read the final answer.
- The rest of the misses are publishers that blocked or timed out on GitHub's network, one that
  needs a free token, and examples with no match.

### Filters on every portal

`check_portals.py` takes a value from one sample table on each of the 901 portals that return
rows, filters by it, and checks that every returned row has it.

| Platform | Portals | Columns listed | Exact filter | Text filter |
| --- | ---: | ---: | ---: | ---: |
| CKAN | 491 | 390 | 353 | 351 |
| Opendatasoft | 258 | 256 | 237 | 237 |
| Socrata | 152 | 151 | 139 | 139 |

An earlier run the same day confirmed exact filters on 383 CKAN portals. The difference is
timeouts. Of the CKAN misses, 44 timed out, 39 samples no longer have a queryable table and 33 had
no short text to test. One portal, Montréal, returned rows that did not match the exact filter.

### Federal registers

`check_registers.py` asks EPA and CMS real questions and prints the answers. The FAA blocks automated
downloads and SAM.gov needs a key, so neither runs in the weekly job.

The weekly [Sales checks](../../../.github/workflows/sales-checks.yml) job runs the live set.
