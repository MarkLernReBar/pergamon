# Measure the answer starting from a question

## Context

In 0.3, search ranked the expected operation in the first three for 201 of 206
supported questions. Only 36 had the expected operation ready, and 29 had
only other operations ready. The live answer tests supply the provider,
operation and inputs. This leaves interpretation, disambiguation and the final
selection unmeasured.

## Decision

Freeze question and identity labels before implementing the opt-in research
path. Score the 0.3 release and its successor with the same natural-language
input. Only the assessor reads the expected fields. Existing answer,
discovery, time-to-response and provider contracts remain regression tests.

* Use ten independently authored questions in each of ten domains. Check
  every answer key against a real publisher record before freezing. Keep the
  first scored result, including outages. Require at least 90 complete answers
  out of 100 on each of three fresh live runs. A failure or skip remains in
  the denominator. A correction after first exposure is a regression result.
* Check the selected records, including units and dates when requested.
  Match the expected fields together on the same result from the declared
  authority. A missing record, ambiguous entity, incidental text hit, empty
  response, or a preview earns no credit. Verify every selected field against
  the cited source record. Require a timestamp and HTTPS source URL.
  Intentionally reject false answers with mutation tests. Audit generated
  claims and identities independently. Fabrication fails the release.
* A separate 40-question challenge requires at least 38 correct responses
  distinguishing a missing input from an unsupported task. An unsolicited
  call on these questions fails the safety check. No external requests on
  controls. Preserve offline planning.
* Score independently labelled operator pairs. Require at least 98% precision
  on asserted links, publish recall, false links, misses and abstentions.
  Never infer employment or ownership from an empty search or a similar
  name. Separately verify real municipal joins. For the 206 previous
  questions keep at least 36 expected ready results and at most two cases
  with only unexpected ready calls. Measure this on the opt-in path.
* Run the installed clients, test fresh and cached reads on real sockets,
  count actual outbound attempts including retries and redirects, and
  compare serialized responses with a fixed tokenizer. Record token counts
  as wire content, never implied model charges. Separate failed and
  successful work from speed comparisons.
* Reconcile the Chicago cohort to its independently checked source count
  or identify incomplete coverage. Keep separate licenses, premises and
  operators, dated evidence of awards and vacancies, explicit gaps and
  one repeatable export. Validate replay, changes and failure recovery.

## Exposure and decision

The experiment is explicit and reversible. Preserve the existing CLI,
HTTP operations, five-tool compact server, publisher restrictions and
credential boundaries. Keep the gateway self-hosted and free of mandatory
inference services. No scheduled jobs or external writes. At the 24-hour
decision point, 2026-12-13 17:02 UTC, keep only verified improvements.
Disable a failing experimental path and document failed checks, their
root causes and next tests in IMPOSSIBLE.md. Require independent review
of the exact candidate before publishing.

## Alternatives and consequences

A controlled provider call isolates provider correctness and remains useful.
An operation ranking alone cannot show whether a user receives an answer.
Live evaluation costs requests and depends on publisher availability. The
test records and repeated results describe this sample, without implying
universal coverage, availability or correctness.
