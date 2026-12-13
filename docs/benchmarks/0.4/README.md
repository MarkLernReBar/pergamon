# Pergamon 0.4 evidence

This report measures what an agent can do **starting from the user's question**.
The evaluator sends the question alone. It receives a table of selected records
and checks the cited facts against independent answer keys. It also measures
when the system should ask for clarification or decline to run.

[Try a question](../../questions.md) · [Protocol](../../adr/0005-question-evaluation.md) · [Run it yourself](../../../scripts/acceptance/README.md) · [Failure log](../../../IMPOSSIBLE.md) · [Earlier release](../0.3/)

## Three repeat runs

On December 13, 2026 UTC, [the frozen runtime](https://github.com/MarkLernReBar/pergamon/commit/977eb5aa40552baa460f8f00f38b9250d2cf11cc)
answered **96 of the same 100 questions** on each of three fresh servers.
It correctly clarified 20 underspecified questions and declined 20 unsupported
ones each time. None of those control requests reached a publisher.
All 288 successful repeats had the same selected rows and made no new
publisher requests. Each run passed on its own.

| Live results | Correct answers | Controls | Failed citation checks | Independent source checks |
| --- | ---: | ---: | ---: | --- |
| [Run 1](run-1.json) | 96 / 100 | 40 / 40 | 0 | [Four confirmed](run-1.audit.json) |
| [Run 2](run-2.json) | 96 / 100 | 40 / 40 | 0 | [Four confirmed](run-2.audit.json) |
| [Run 3](run-3.json) | 96 / 100 | 40 / 40 | 0 | [Four confirmed](run-3.audit.json) |

**The same four questions missed the frozen key.** A separate audit checked
two weather readings, the bank and the population value. It confirmed the
values at the time of each run. It did not change any score. One of the
two weather readings, Pittsburgh, already fell within the original tolerance.

- **Seattle temperature.** The key expects 1.9 °C within half a degree.
  At the first read the publisher reported 4.6 °C for the selected grid and time.
- **Kyoto coordinates.** The key requires the OpenStreetMap relation. The
  first point comes from GeoNames. The report keeps the other map point as
  an unresolved reference. The two authorities use different coordinates.
- **Simmons Bank.** The FDIC reports 663245 for the bank and 1094828 for
  its holding company. The key expects the parent's number for the bank.
- **Population of Japan in 2020.** The live value is 126,261,000. The key
  requires an older identifier that could collide across indicators. The
  [new record ID](../../adr/0006-observation-and-institution-identifiers.md)
  includes the series code.

These are repeatability measurements after development. Performance on
fresh language is a separate question. Keep the first-exposure results below
beside these scores when evaluating a deployment.

## What the comparison measures

The [0.3 baseline](../0.3/questions.json) passes the user's text to `plan` and,
if the plan has ready calls, submits them to `records`. The grader takes the lead
record from each source. The opt-in 0.4 path uses `POST /v1/ask` and grades the
rows selected by the product. The old workflow can still be useful with an agent
that supplies additional information. Neither run lets an outside model pick the
correct record from the results.

Each panel contains ten questions in each of ten domains, 20 requests needing a
clarification and 20 unsupported tasks. The [first](../../../scripts/acceptance/cases/)
and [second](../../../scripts/acceptance/field/) panels use different wording.
They share some real records. The additional wording exercises keep the same
answer keys. Once a failure informed a change, later scores on that panel are
regression measurements. These tests do not estimate accuracy on arbitrary questions.

**How a row gets credit.** The assessor requires a complete result with each
requested set of facts on the selected record from the expected authority.
Incidental search hits, candidates, conflicting facts, unresolved rows, missing
dates or units and missing sources lose credit. The harness checks selected
values against the cited record, URL and time against successful HTTP traffic
observed in that run, and the repeat against the first result's row digest.
It intercepts attempts to contact publishers for controls. It counts a blocked
attempt as a failure. The receipts retain identifiers, hosts, hashes, scores
and measurements. Rerun with a private raw directory to inspect the underlying
responses. A digest by itself cannot re-establish the source facts.

### First attempts and the second panel

| First exposure | Complete | Correct controls | Attempts stopped on controls |
| --- | ---: | ---: | ---: |
| [First panel](first-attempts/questions.json) at `f57e989` | 30 / 100 | 25 / 40 | 5 |
| [Second panel](first-attempts/field.json) at `99ede5b` | 17 / 100 | 28 / 40 | 5 |
| [Second panel reworded](first-attempts/field-rephrased.json) at `684b374` | 85 / 100 | 32 / 40 | 1 |
| [First panel reworded](first-attempts/questions-rephrased.json) at `9b54ce0` | 78 / 100 | 36 / 40 | 0 |
| [Independent confirmation](first-attempts/confirmation.json) at `977eb5a` | 74 / 100 | 35 / 40 | 2 |

**Unfamiliar phrasing remains a limitation.** The confirmation author saw the
questions without their answer keys. The same build that solved 96 familiar
questions missed 26 with new wording. A package search selected an incidental
word. The museum lookup selected a sketch the user had excluded. Both cited
real records. The harness stopped requests about a bank's deposit rate and a
nonprofit's registration before sending anything. The production service
does not have the evaluator's interception mechanism. Preview the calls before
running a sensitive query. Subsequent tests on the same wording measure fixes
to known problems.

The first panel's initial result predates the stronger check that binds
evidence to individual answer rows. The other first attempts, both 0.3
baselines and the current measurements use `bound-rows-v2`. The second
panel also exposed [one false identity match](first-attempts/field-identities.json).
The resolver now treats conflicting registration claims as unresolved.

The [second panel](field.json) at `9b54ce0` and its [alternate wording](field-rephrased.json)
at `cdffbfc` each passed 98 of 100 with 40 correct control decisions, zero
control requests and zero failed citation checks. Both unresolved tasks
are retained. The Camden National Bank has a national charter. The expected
state is a headquarters location. The book search selected the requested
work and title, but the first publication years disagreed. Both results
stayed partial.

An [intermediate run](first-attempts/field-warm-recheck.json) on alternate
wording returned the same answer twice but retried a failed lookup on
the repeat. Requiring evidence of a Python project before a package-index
lookup removed that request. All 98 warm repeats then passed.

The first panel had already scored [95](first-attempts/before-wording-fixes-1.json),
[96](first-attempts/before-wording-fixes-2.json) and
[95](first-attempts/before-wording-fixes-3.json) when the additional wording
test exposed a wrong publication and ordinary words interpreted as package
names. Those earlier runs also included an exchange-rate timeout and a
temporary literature-index failure. After corrections, a
[film request](first-attempts/archive-regression.json) mistook a conjunction
for a supplied identifier. We fixed the parser and restarted the three-run
test. The earlier measurements are preserved here to show why passing the
aggregate threshold alone was insufficient.

### Reading latency and cost

Times are end-to-end per question over local HTTP. The first pass starts
with an empty cache shared across the panel. Repeats run immediately after
each successful question. Publisher requests include retries. The token
totals use `o200k_base` on the serialized responses, excluding controls.
They measure how much text an agent would have to read if it loaded the
entire response. Pergamon needs no paid model to run these tasks.

| Panel and pass | Correct | Median | p95 | Publisher attempts | Response tokens |
| --- | ---: | ---: | ---: | ---: | ---: |
| [0.3 first](../0.3/questions.json) | 0 / 100 | 2.02 ms | 250.28 ms | 14 | 42,660 |
| [0.3 second](../0.3/field.json) | 0 / 100 | 2.28 ms | 116.73 ms | 7 | 36,258 |
| [0.4 first, run 1](run-1.json) | 96 / 100 | 282.95 ms | 886.51 ms | 147 | 209,924 |
| Run 1 warm | 96 / 96 | 8.36 ms | 34.00 ms | 0 | 202,894 |
| [0.4 first, run 2](run-2.json) | 96 / 100 | 282.38 ms | 1,073.69 ms | 152 | 209,841 |
| Run 2 warm | 96 / 96 | 14.25 ms | 42.01 ms | 0 | 202,810 |
| [0.4 first, run 3](run-3.json) | 96 / 100 | 277.45 ms | 891.28 ms | 147 | 209,962 |
| Run 3 warm | 96 / 96 | 14.59 ms | 36.41 ms | 0 | 202,931 |
| [0.4 second](field.json) | 98 / 100 | 349.41 ms | 1,932.84 ms | 167 | 296,145 |
| 0.4 second warm | 98 / 98 | 16.51 ms | 42.80 ms | 0 | 285,057 |
| [0.4 second reworded](field-rephrased.json) | 98 / 100 | 288.94 ms | 1,866.65 ms | 170 | 296,710 |
| 0.4 second reworded warm | 98 / 98 | 8.40 ms | 25.40 ms | 0 | 285,572 |

The old planner often stopped before fetching any evidence. It had no
successful unattended answers to repeat. A per-success latency comparison
would be undefined. The full reports in 0.4 are larger and take longer
because they include source records, attempts and field-level citations.
For an agent that needs only a few rows first, see the brief measurement below.

## Planning and identity

| Inputs | Earlier result | 0.4 result |
| --- | ---: | ---: |
| Expected operation in first three suggestions | 201 / 206 | 202 / 206 |
| At least one expected operation ready | 36 / 206 | 117 / 206 |
| Ready operations, all unexpected | 29 / 206 | 1 / 206 |

See the [original plans](../0.3/planning.json) and [question-aware plans](planning.json).
The remaining mismatch asks for Lisbon's weekend forecast. The initial plan
geocodes Lisbon. The label expects a forecast operation immediately. The
comparison keeps that mismatch. Four plans include an unexpected ready
operation, including that one. Planning alone cannot prove the final answer.

There are **205 distinct texts**. The historic denominator counts one npm
question twice, once per panel. Counting it once gives 36 ready in 0.3 and
116 in 0.4. Of the original 36, 31 still have a matching call. Five formerly
ran without any options, ignoring a membership country, two subject filters
or two station locations. The opt-in planner withholds these calls. The
unchanged default planner remains available.

This comparison exposed two genuine losses during development. We restored
the current global market snapshot and the Hacker News top feed. The
[feed check](../../../tests/test_public_snapshots.py) inspected the units of
the market indicators and compared three stories with the individual
publisher records. The news result cites both the ordered feed and the
story URLs. Historical and filtered questions cannot use these defaults.

| Labeled pairs | Correct matches | False matches | Missed matches | Unresolved decisions | Precision | Recall |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| [First](identities.json) | 34 | 0 | 16 | 26 | 100% | 68% |
| [Second](field-identities.json) | 45 | 0 | 5 | 23 | 100% | 90% |

Each panel has 50 positive and 50 negative constructed examples. Unresolved
positives count as misses. Unresolved negatives are counted among pairs left
unlinked. The unresolved column overlaps those categories. Aggregate precision
is 79 correct out of 79 asserted matches. Recall is 79 of 100 known matches.
These figures describe the labeled pairs only. Real-world links need their own
checks.

## Chicago, from license to evidence

The [independent City register query](chicago-check.json) returned the same 50
accounts as the [installed MCP run](chicago-brief.json). The run reconciled
891 selected cells across ten pages with the full report and its CSV. All 30
logical calls completed. **The result is partial.**

- The City query used commercial HVAC activity 902, licenses in term on December
  12, 2026, and Chicago addresses. It covered 50 licenses held by 50 legal
  operators. Separate accounts can serve the same brand. Companies based
  elsewhere can serve the same market.
- All 50 operators entered the municipal vendor search. A unique matching
  vendor leads to at most 20 dated records, newest first. The example links
  Anchor Mechanical to purchase order 40897. Approval does not prove payment.
- Federal recipient checks covered 44 operators. The run read 18 pages from
  17 searches. A separate recipient and address check on the award linked one
  operator to contract 36C25221P0708. The contract ended in 2021. Its value
  is USD 94,562. A historical contract cannot establish present demand.
- Four employer pages were checked. Three listed eight roles without posting
  dates. One had an undated hiring statement, recorded separately. The other
  46 employers remain unchecked. A role is a lead to verify with its employer.

[Open six cited examples](chicago-sample.json) or
[inspect the interactive study](https://marklernrebar.github.io/pergamon/#study).
The excerpt selects operators with evidence. It is unsuitable for estimating
prevalence. The public measurement omits lists of unchecked account keys. A
full local run preserves those lists and all original citations.

The full MCP response measured 81,463 tokens. The first five-row brief measured
11,677 with the same tokenizer, about 86% less to read first. Fetching all
pages repeats shared context. Save the report or CSV resource for the complete
dataset. Reading those resources does not contact publishers again.

**What changed on refresh?** In the [two recorded comparisons](refresh.json),
the City investigation repeated 30 reads without cache hits. All 50 row
fingerprints stayed the same. A separate live satellite position lookup
changed one row and the exported changes contained that key alone. The
receipts include times, counts and digests. Refresh rereads the requested
window. Only the change export is incremental. Missing rows in an incomplete
window remain unobserved.

## Other live checks

- **New operations.** [Twelve cases](new-operations.json) on a fresh Docker
  instance covered all seven additions. Each case checked the expected record
  or value, provider credit, original HTTPS response and compact records from
  the same cached fetch. These include state bank charters, UK charity
  registrations, historical US economic observations and employer pages.
  Earlier data on the rest of the registry is in the [0.3 report](../../reliability.md).
- **Existing workflows.** [The structured-input MCP suite](structured.json)
  passed 18 tasks and 357 checks in 30 tool calls. The SEC task had no
  configured contact address and is recorded as skipped. This is a separate
  task from routing the question without arguments.
- **Clean installations.** [Two independent agents](agent-installs.json)
  installed wheels without a checkout. Each previewed and completed three
  tasks. They shared two questions. The trials checked all observed providers
  against the previews and eight CSV rows against the saved reports. On the
  Paris example, an empty English search led to a French label in Wikidata
  and then to four relevant datasets in the city catalog. The English
  non-match remains in the JSON.
- **Browser.** The [live workspace exercise](../../../tests/workbench.mjs)
  covered a conditional provider preview, EIN lookup, original evidence,
  matching JSON and CSV, refusal of a changed field, offline reopening and
  a live refresh at 390 and 1,366 pixels. The browser ran on the local
  service. The public site contains the directory and a recorded example.

## Cache load

The test runs a local Uvicorn server. Five cold questions verify specific
facts. A burst against one new DOI checks coalescing. The sustained phase
reads only previously cached data with 12 workers. The reported speed
includes the local client. It cannot be used to estimate publisher capacity.

| Run | Requests per second | Median | p95 |
| --- | ---: | ---: | ---: |
| [Historical 0.3, 60 seconds](../../live-benchmark.json) | 815.84 | 12.49 ms | 16.75 ms |
| [0.4 wheel, 60 seconds](load/wheel.json) | 249.32 | 28.14 ms | 97.41 ms |
| [0.3 locked, 18 seconds](load/0.3-locked.json) | 229.24 | 30.82 ms | 82.43 ms |
| [0.4 locked, 18 seconds](load/0.4-locked.json) | 251.35 | 24.87 ms | 85.99 ms |
| [0.4 fresh, 18 seconds](load/0.4-fresh.json) | 240.81 | 28.38 ms | 105.87 ms |
| [0.3 fresh, 18 seconds](load/0.3-fresh.json) | 302.62 | 19.42 ms | 67.22 ms |

The historical one-minute result was faster. We repeated both revisions on
the same machine in opposite orders. The locked environment used FastAPI
0.167.0. A fresh wheel environment used 0.168.0. Both used Python 3.12.13.
The ordering changed and the measurements do not establish a speedup.
Use the same dependency set and an isolated host for a performance decision.

The 0.4 minute run made 14,964 warm requests with zero errors and zero
misses. The five cold requests took 102–300 ms each. Sixteen identical
callers received one distinct retrieval timestamp, one miss and 15 hits.
That is evidence from the gateway. The benchmark has no independent
counter at the upstream service.
