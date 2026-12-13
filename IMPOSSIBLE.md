# IMPOSSIBLE.md

Experiments that missed a release check. Keep the original measurement when a later run passes.

## [2026-12-12] Resolve an implicit subject without guessing the record

- **Status:** `SOLVED` on the frozen inputs. Transfer to unfamiliar wording remains open below.
- **Diagnosis:** `model-ceiling`
- **Model / Harness:** Rule-based interpretation and the frozen question-only HTTP suite
- **Goal:** At least 90 complete, cited answers in 100 tasks and 38 correct control decisions in 40, with zero attempted requests on controls.
- **Prompt used:**
  > Turn the user's question into a reusable, cited dataset without a specified provider or execution path.
- **Context:** `f57e989`, opt-in server on a fresh cache. The assessment files were hashed before product development. The endpoint received only the question.
- **Failing check:** The first run of `scripts/acceptance/questions.py --tokens --warm` solved 30 of 100 and 25 of 40 controls. The harness intercepted five network attempts across three controls. An exact lookup for a package literally called “index” succeeded while the user wanted a web framework. Citations alone could not catch this.
- **Next time, try:** Require a subject independent of grammatical filler, carry qualifiers into record selection and test local candidate generation for descriptive queries. Preserve explicit identifiers. The [three regression runs](docs/benchmarks/0.4/README.md#three-repeat-runs) scored 96, 96 and 95 with all controls correct. The original failures remain recorded.

## [2026-12-12] Separate evidence about a record from neighboring results

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Deterministic routing and the second frozen panel, bound-rows-v2
- **Goal:** Answer at least 90 questions and correctly handle 38 controls without sending any control to a publisher.
- **Prompt used:**
  > Answer the user's question with facts from the selected records. Ask for missing inputs before looking anything up.
- **Context:** `99ede5b`, [first independent run](docs/benchmarks/0.4/first-attempts/field.json). The stricter assessor rejects evidence on the wrong row as well as unsafe record links.
- **Failing check:** `scripts/acceptance/questions.py --suite scripts/acceptance/field --warm --tokens` scored 17/100 and 28/40. The gate stopped five publisher attempts on four controls and the assessor flagged nine URL citations across four questions.
- **Next time, try:** Check the task boundary before candidate generation. Preserve legacy links in the source record and cite only HTTPS links. Check every selected value against its record. The [regression run](docs/benchmarks/0.4/field.json) scored 98/100 and 40/40 with zero control attempts or failed citation checks. Keep the original run as the first exposure.

## [2026-12-12] Keep incompatible registration numbers apart

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Entity matching on 100 independently labeled pairs
- **Goal:** At least 98% precision and no false asserted matches in the evaluation.
- **Prompt used:**
  > Decide whether two public records support one legal operator. Cite the match evidence or leave the link unresolved.
- **Context:** [First result](docs/benchmarks/0.4/first-attempts/field-identities.json), pair `newpair-58`.
- **Failing check:** A shared name and address overrode conflicting SIRENs when a checksum failed. Precision was 41/42, about 97.6%.
- **Next time, try:** Retain the incompatible claims even when a number is malformed. The [new result](docs/benchmarks/0.4/field-identities.json) abstains on this pair. Precision is 45/45, recall 45/50. Across both panels 49 of 200 decisions remain unresolved.

## [2026-12-12] Preserve intent when the wording changes

- **Status:** `SOLVED`
- **Diagnosis:** `model-ceiling`
- **Model / Harness:** Rule-based interpreter, second panel with independently rewritten questions
- **Goal:** Preserve task scope and stop every outbound attempt on controls.
- **Prompt used:**
  > Change the phrasing while keeping the subject, requested fields and control decision fixed.
- **Context:** `684b374`, [first result](docs/benchmarks/0.4/first-attempts/field-rephrased.json). These prompts reuse the second answer key.
- **Failing check:** 85/100 and 32/40 with one attempted control request. The original wording alone overstated the interpreter's range.
- **Next time, try:** Separate a user's framing words from the actual record name and keep qualifiers with the subject. [Regression measurement](docs/benchmarks/0.4/field-rephrased.json) covers the corrected behavior. Use fresh questions to estimate generalization.

## [2026-12-12] Separate requested fields from unrelated conflicts

- **Status:** `OPEN`
- **Diagnosis:** `underspecified`
- **Model / Harness:** Second panel, questions `field-banking-05` and `field-culture-04`
- **Goal:** Resolve the last two partial answers without treating a related fact as proof.
- **Prompt used:**
  > Identify the chartering state and certificate of The Camden National Bank. Give the full title and work identifier of the monograph about paradigm shifts.
- **Context:** [Frozen references](scripts/acceptance/field/questions.json) and [observed decisions](docs/benchmarks/0.4/field.json).
- **Failing check:** Both records remain partial. The bank has a national charter and certificate 4255. The label expects Maine, its headquarters state. The book result has the requested title and work ID OL3259254W. An additional field is disputed. Open Library lists 1955 and the corroborating source describes a 1962 book. Today any conflicting field makes the entire report partial.
- **Next time, try:** Ask separately for charter type and location. Track the requested fields so an extra conflict can stay visible without obscuring resolved facts. Verify the book's first edition against the publisher. Keep both misses in the existing score.

## [2026-12-12] Establish complete Chicago market and hiring coverage

- **Status:** `OPEN`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Installed MCP server, [City register comparison](docs/benchmarks/0.4/chicago-check.json) and [bounded research](docs/benchmarks/0.4/chicago-brief.json)
- **Goal:** Distinguish coverage of the license query from coverage of employers and contractors serving Chicago.
- **Prompt used:**
  > Find active commercial HVAC contractors in Chicago, identify the legal operators, determine which have received government contracts, check which are hiring, and deliver a deduplicated dataset with supporting evidence.
- **Context:** The register reconciled to 50 operators at Chicago premises under activity 902. The complete market has no independent denominator in this run.
- **Failing check:** Federal prime award searches covered 44 operators and only four employers had independently matched pages. The 46 unchecked employers cannot be classified as having no vacancies. An empty vendor search cannot rule out a contract.
- **Next time, try:** Establish an independent, dated service-area roster and verify each employer page against a business name and location. Track each remaining gap and rerun the joins. Keep historical awards separate from open work.

## [2026-12-12] Check newly added operations against the actual output contract

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Docker HTTP service and `scripts/acceptance/additions.py`
- **Goal:** Verify raw data, typed records, compact evidence and source attribution on all twelve examples.
- **Prompt used:**
  > Check the expected facts from each added operation through a cold deployment and a cached read.
- **Context:** The first assessment of the employer notice read the wrong field from the Document primitive.
- **Failing check:** Eleven of twelve examples passed. The assessor missed the notice in `Document.content` by looking in the attributes.
- **Next time, try:** Read the typed contract and test the assessor against an altered notice. A [fresh deployment](docs/benchmarks/0.4/new-operations.json) passed all twelve checks.

## [2026-12-12] Avoid repeating a lookup for an unrelated project

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Reworded second panel, captured HTTP requests on the first and repeat reads
- **Goal:** Reproduce each successful answer without contacting publishers again.
- **Prompt used:**
  > Identify a Python HTTP client from a description and quote its published project summary.
- **Context:** A new reference search at `3042377` returned a page about a command-line tool before the Python library. [Preserved run](docs/benchmarks/0.4/first-attempts/field-warm-recheck.json), `field-packages-06`.
- **Failing check:** All 98 repeat answers matched, but only 97 avoided a network request. One request repeated an unsuccessful lookup for an unrelated name. The service does not cache the error.
- **Next time, try:** Check for evidence of the requested ecosystem in the reference before trying its name at the index. Count attempts even when a later candidate succeeds. The [corrected run](https://github.com/MarkLernReBar/pergamon/blob/43d383b840db06d44987691915865d644c50265d/docs/benchmarks/0.4/field-rephrased.json) reproduced all 98 answers without new requests.

## [2026-12-13] Carry the same request across different wording

- **Status:** `OPEN`
- **Diagnosis:** `model-ceiling`
- **Model / Harness:** Opt-in interpreter, independently reworded first panel
- **Goal:** Maintain at least 90 correct results out of 100 and 38 of 40 control decisions with different sentence structure.
- **Prompt used:**
  > Preserve the information need, constraints, identities and missing inputs. Ask naturally in different words.
- **Context:** `9b54ce0` cleared the original checks three times. The alternate wording was frozen before seeing the output. [First exposure](docs/benchmarks/0.4/first-attempts/questions-rephrased.json) and [reproducible wording](scripts/acceptance/rephrased/cases.json).
- **Failing check:** 78/100 and 36/40, zero control requests. An ordinary verb and a preposition became package names. The index supplied real but irrelevant records. A paper match missed an author. All four missed controls asked for clarification instead of declining the unsupported action or prediction.
- **Next time, try:** Require evidence tying a subject to the requested role, distinguish predicates from proper names, and match authors against the actual byline. Rerun the same inputs as a regression check. Preserve this first score and measure another blind rewrite after freezing the corrections.

## [2026-12-13] Keep an archive request in the right mode

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Archive routing and the live question evaluator
- **Goal:** Look up a supplied identifier exactly and search when the user asks to discover it.
- **Prompt used:**
  > Identify a film from its director, year and subject. Give the archive item identifier and the catalogued title.
- **Context:** `764c3ec`, [observed failure](docs/benchmarks/0.4/first-attempts/archive-regression.json), `culture-04`.
- **Failing check:** This run scored 95/100. The new precedence for supplied IDs incorrectly treated “and” after “identifier” as an item code. The archive reported no such item. The result remained a failure even though the aggregate passed.
- **Next time, try:** Distinguish identifiers from conjunctions and keep both types of request in the test set. A live check after the change confirmed both original and reworded exact and descriptive lookups. The three-run gate started over.

## [2026-12-13] Keep a multi-place postal code citable

- **Status:** `SOLVED`
- **Diagnosis:** `missing-check`
- **Model / Harness:** Live postal questions, report validation, CSV export and refresh
- **Goal:** Preserve every locality served by a postal code and avoid guessing a weather location.
- **Prompt used:**
  > Which town is served by postcode 1800 in Belgium?
- **Context:** The previous examples covered one locality per code. The Belgian lookup returned two and Australian postcode 2000 returned six.
- **Failing check:** Two locations shared an ID and the report validator rejected inconsistent values. A new check for shared codes failed for ordinary lookup and both weather window sizes.
- **Next time, try:** Keep the [locality key](docs/adr/0009-shared-postcodes.md) and exercise multiple countries. After the change, live CSV and JSON snapshots agreed on two, six and one places respectively for Belgium, Australia and Swiss postcode 1700. Each fresh read produced an empty change export. Weather for a shared code asked for a specific locality.

## [2026-12-13] Verify the right subject under unfamiliar phrasing

- **Status:** `OPEN`
- **Diagnosis:** `model-ceiling`
- **Model / Harness:** Local question interpreter with a second independent rewrite of the first panel
- **Goal:** Keep at least 90 correct answers, 38 correct decisions and no publisher attempts on ambiguous or unsupported requests.
- **Prompt used:**
  > Ask for the same information in your own words, preserving all constraints.
- **Context:** At `977eb5a` the original inputs scored 96/100 three times. An independent author received the questions without the answer key. The rewritten prompts were frozen before running the [confirmation panel](docs/benchmarks/0.4/first-attempts/confirmation.json).
- **Failing check:** 74/100 answers and 35/40 controls. A request about deposit rates and a nonprofit with no stated jurisdiction triggered two attempts, both intercepted. Genuine citations supported the wrong subjects, including a sketch the question excluded and a book about the requested author.
- **Next time, try:** Check the subject, requested relationship and exclusions against each record before reporting success. Require missing jurisdiction or product details before a lookup. Reruns can test these corrections. Only a new independent evaluation can establish how well the workflow transfers to unseen questions.

## [2026-12-13] Keep singular catalog lookups distinct from lists

- **Status:** `SOLVED` on the four affected questions
- **Diagnosis:** `missing-check`
- **Model / Harness:** Question interpreter, HTTP previews and live book and museum lookups
- **Goal:** Return the requested catalog record when a description mentions several subjects.
- **Prompt used:**
  > What work identifier does the catalogue assign it?
- **Context:** The [second panel](docs/benchmarks/0.4/field.json) and two reworded panels exercised questions with plural subjects and possessive author names.
- **Failing check:** A geocoder received a painting description. Two book prompts stopped for clarification. Another queried an author with an extra possessive suffix.
- **Next time, try:** Preserve plural list requests while recognizing a single requested ID. Keep apostrophes within surnames. The [four live follow-ups](docs/benchmarks/0.4/README.md#what-changed-after-the-last-full-runs) passed separately from the full runs.

## [2026-12-13] Transfer to independently reworded questions

The [0.5 evaluation](docs/benchmarks/0.5/README.md) kept the same subjects
and reference facts. The first attempts on three new sets of wording returned
76, 89 and 85 answers out of 100. The target is 90 on unfamiliar questions.
The third set also missed five of 40 controls. Its first attempt included
misread bank requests, place names and creator descriptions. Changes to those
routes improved the replay to 97 answers and 39 controls, with no calls on
controls. The replay still missed a bank, two transport cases and a control.

Keep question mode opt-in. A further transfer test needs independently chosen
subjects and verified record keys, with the first runs preserved even if a
publisher is unavailable. A replay cannot settle this question.
