# IMPOSSIBLE.md

Experiments that missed a release check. Keep the original measurement when a later run passes.

## [2026-12-12] Resolve an implicit subject without guessing the record

- **Status:** `OPEN`
- **Diagnosis:** `model-ceiling`
- **Model / Harness:** Rule-based interpretation and the frozen question-only HTTP suite
- **Goal:** At least 90 complete, cited answers in 100 tasks and 38 correct control decisions in 40, with zero attempted requests on controls.
- **Prompt used:**
  > Turn the user's question into a reusable, cited dataset without a specified provider or execution path.
- **Context:** `f57e989`, opt-in server on a fresh cache. The assessment files were hashed before product development. The endpoint received only the question.
- **Failing check:** The first run of `scripts/acceptance/questions.py --tokens --warm` solved 30 of 100 and 25 of 40 controls. The harness intercepted five network attempts across three controls. An exact lookup for a package literally called “index” succeeded while the user wanted a web framework. Citations alone could not catch this.
- **Next time, try:** Require a subject independent of grammatical filler, carry qualifiers into record selection and test local candidate generation for descriptive queries. Preserve explicit identifiers. Recheck the same cases and label follow-up scores as regression results.
