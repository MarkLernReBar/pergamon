# Pergamon 0.9 evidence

**Agents selected 98 of 100 target records.** They handled 37 of 40 ambiguous or unsupported requests correctly. The standalone question interpreter answered 67 of 100 on its first run. This trial measures selection of records and fields. It cannot establish the quality of a written answer or performance on arbitrary questions.

[Inspect all 140 prompts](https://marklernrebar.github.io/pergamon/results.html?release=0.9) · [First selections](agent-records.json) · [First standalone run](transfer-first.json) · [Earlier study](../0.6/README.md)

## First attempts

Ten independent Claude Sonnet 5.5 sessions used the same installed development wheel. Each saw ten public questions in one domain, four mixed controls and the [task instructions](agent-instructions.txt). We instructed agents to run `plan --ask` on each prompt before requesting records. This runs the same local interpreter as question mode and gives the agent a proposed action or a reason to ask for clarification. The agent could choose a different source or action. We did not measure agents without that guidance. Agents had local discovery and at most 20 recorded reads per prompt through the compact records endpoint. They could see the records they requested. They did not see the answer key. The limited [provider list](agent-sources.json) constrains what the result measures.

Separate authors prepared the [questions, target IDs and controls](../../../scripts/acceptance/transfer) before testing. All 100 target record IDs differ from the earlier open, unseen and holdout panels. Each selection had to match the independently recorded ID, expected publisher and all required facts from the same record. Across the 98 passes, 344 fields satisfied 345 checks. One title had two required phrases. The server observed 125 publisher requests for 120 record reads. It checked successful response URLs and retrieval times against its own network observations. No citation check failed.

| Measure | Agent selecting records | Standalone question interpreter |
| --- | ---: | ---: |
| Research questions correct | 98 / 100 | 67 / 100 |
| Controls correct | 37 / 40 | 29 / 40 |
| Publisher attempts blocked on controls | 0 | 3 |
| Bad citations detected | 0 | 0 |

One agent tried to read an App Store listing without a storefront. The trial rejected the source before a publisher request. The attempted read still counts as a failure. Two agents missed the need to clarify the annual filing form or register. The question interpreter made three publisher attempts on two controls. The test intercepted them before transmission. Both first runs missed the target of 38 correct controls and no unsolicited reads.

The two missed research questions concerned paintings. The answer key used the Art Institute’s numeric API ID for “object number”. Museum staff can also use the reference assigned on acquisition. The first tool exposed only the API ID. The agent left both questions unanswered. The updated adapter returns both identifiers when available. [Four subsequent checks](museum-identifiers.json) verified the distinction for both paintings through search and detail. The [museum API reference](https://api.artic.edu/docs/) describes the reference field as `main_reference_number`. The original grades stand.

The [identity test](transfer-identity.json) used 100 independently labelled synthetic pairs. It linked 47 of 50 matching pairs and kept 50 different pairs separate. Three matches remained unresolved. That gives 100% precision and 94% recall on this set.

## Replay after fixes

We used the first results to improve the tools. Ten fresh sessions of the same model and a separate run of the built-in interpreter then repeated the same prompts with the same grading rules. These results measure the fixes on familiar questions. The first attempts above are the evidence for new questions.

| Measure | [Agent selections](agent-replay.json) | [Standalone interpreter](transfer-replay.json) |
| --- | ---: | ---: |
| Research questions correct | 100 / 100 | 97 / 100 |
| Controls correct | 39 / 40 | 40 / 40 |
| Publisher attempts on controls | 0 | 0 |
| Bad citations detected | 0 | 0 |

Agents used 118 record reads and 121 publisher requests. One session reported a miss instead of asking which annual report form the user meant. No agent requested a record on a control. The replay file records decisions, selected IDs and hashes of the underlying captures. It omits the raw responses.

The interpreter made 176 publisher requests. A second pass returned all 97 successful answers from cache with no publisher requests. Three questions missed the original criteria.

- **Charity registration.** Find That Charity timed out. OpenCharities returned the expected charity number, company number and registration date for Battersea Dogs’ and Cats’ Home. The score requires the original publisher.
- **Museum title.** Cleveland holds a sculpture and a painting titled *Krishna Lifting Mount Govardhan*. The question omitted the medium. The interpreter presented both candidates. The agent chose the sculpture in the answer key, although the wording admits both.
- **Package description.** The interpreter needed a package name to look up a quoted summary on PyPI. The agent supplied a candidate and verified its summary and license against the record.

## New direct data sources

All [eight operation trials](operation-trials.json) returned records, with 16 retained across 14 publisher requests. Each input was read once through the compact endpoint. The full endpoint then had to return the same source URLs and matching IDs, titles and record types from cache. This checks those particular inputs. The public catalog also includes other sources that require local setup.

| Source | Evidence checked | Limits |
| --- | --- | --- |
| Harvard Caselaw Access Project | Volume 347, page 483 led to file 0483-01 and the May 17, 1954 decision. | Cases may share a page. Verify names and court against the scan. |
| Washington State Legislature | The 2025–26 record for bill 1217 contained four versions. The EHB history continued onto a second page. | Repeated actions and conflicting status rows remain visible. |
| Federal Election Commission | PAC C00004275 had $3,746,941.73 in receipts through December 31, 2024. | Committee totals cover one reporting cycle. |
| US Census Bureau | County GEOID 36061 returned a GeoJSON MultiPolygon with three parts. | The geography reflects the published layer vintage. |
| MusicBrainz | An American edition of *OK Computer* had 12 listed tracks. Their times added up to the edition total. | Durations depend on edition and completeness of the track list. |

[Run the example calls](../../agent-workflows.md#direct-public-lookups). The record checks can be repeated independently of any language model.

## Reproduce

Use a checkout with the development dependencies installed. This verifies archived IDs, required fields, prompts and grades offline. It cannot reobserve past network traffic. Raw response bodies and model conversations stay outside the public report.

```sh
uv run --frozen python scripts/acceptance/verify_selections.py --release 0.9
uv run --frozen python scripts/acceptance/identities.py --suite scripts/acceptance/transfer --output /tmp/identity-report.json
```

The following commands make live public reads. Use a new output path. Records can change.

```sh
uv run --frozen python scripts/acceptance/verify_selections.py --release 0.9 --live transfer-companies-01
uv run --frozen python scripts/acceptance/recheck_operations.py --release 0.9 --output /tmp/operation-report.json
uv run --frozen python scripts/acceptance/questions.py --suite scripts/acceptance/transfer --warm --output /tmp/question-report.json
```

To repeat the selection exercise, run this from a checkout on macOS or Linux. Use a fresh directory for every run.

```sh
uv run --frozen python scripts/acceptance/agent_trial.py prepare /tmp/pergamon-trial
```

Give each operator or local agent its own folder (`a01` to `a10`) and the instructions in its `brief.txt`. The supplied `./pergamon` command supports local discovery. Use `./read` for every record request. Save the decisions as `answers.json` in each folder. The operator must keep other folders, source files and expected answers out of the session. This is a study protocol. The folders provide no security isolation. Keep the working directory private because it contains the responses.

```sh
uv run --frozen python scripts/acceptance/agent_trial.py score /tmp/pergamon-trial --output /tmp/selection-report.json
```

The scorer checks each submitted record against its original read. It charges a control attempt even if the publisher was never contacted. The runner invokes no hosted model and includes no credentials. The agent or operator is supplied separately. Repeating a public test uses known questions. Use new subjects to measure generalization.
