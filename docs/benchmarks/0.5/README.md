# Pergamon 0.5 evidence

The strongest result on **previously unseen wording** was 89 correct answers
out of 100. That falls short of the target of 90. An agent choosing tools can
also use the structured gateway directly. Discovery and answer accuracy
measure different parts of that work.

[Task inventory](../../assets/coverage.json) · [Try the workflows](../../agent-workflows.md) · [Evaluation protocol](../../../scripts/acceptance/README.md)

## Find an operation

A separate evaluator used the published directory and workflow descriptions
to write 30 questions and identify acceptable tools before testing discovery.
The first three suggestions included an expected operation on
[27 of 30 questions](discovery-before.json). After updating the index,
[the replay](../../routing-evaluation.json) scored 30/30, with 26 first choices.
The two existing sets scored 139/143 and 62/63 in the top three. The gateway
returned no matches for all 21 unsupported prompts in those sets. These checks
do not run the operations or establish that any answer is correct.

The task inventory covers 56 jobs. It links 99 distinct operations, with
26 direct matches, 25 partial matches, four gaps and one unassessed job.
These are editorial assessments. A match can require credentials,
a known identifier or a particular jurisdiction.

## Run a specialist lookup

[Six live examples](library.json) passed on December 13, 2026 UTC. The checks
used a new gateway process and compared compact cached records with the
original reads. Each receipt includes the publisher host, retrieval time,
record count, content digest and timings.

| Source | Checks |
| --- | --- |
| Crossref | Matched the journal ISSN, verified outgoing references and pagination, and found a correction and a retraction for the intended paper. |
| Apple | Matched the UK and US app records to the expected app and bundle IDs. Verified each podcast episode's show ID and GUID. |
| SEC | [Three checks stopped locally](sec-unconfigured.json) because no operator contact was configured. No request reached the SEC. Issuer search, XBRL observations and historical filings have fixture tests only in this evaluation. |

[Twelve release samples](../../assets/checks.json) include the six library checks
and public lookups for Bluesky, Steam and versioned documentation. The
[daily job](https://github.com/MarkLernReBar/pergamon/actions/workflows/provider-checks.yml)
tests those examples through a fresh gateway. Its summary gives record counts
and timings. The downloadable report retains errors as well as successes.
Run locally with `uv run --frozen python scripts/acceptance/monitor.py --output checks.json`.

The separate [filings import](../../public-filings.md) returned 2,270 Apple filings
and 25,135 facts. The newest imported Apple filing was dated October 22, 2026.
The gateway returned the issuer, archived 10-Ks and accounts payable facts
without contacting the SEC. This verifies the independent dataset route only.

## Answer questions without choosing a source

Three independent panels reworded the 100 questions and 40 controls in the
[field set](../../../scripts/acceptance/field/) from question text alone.
The subjects and answer keys are shared across runs. This tests changes in
wording, not transfer to new subjects. The writers received no answer key. Each
first run occurred before inspecting that panel's misses. The same prompts
were then used to diagnose and retest the implementation. Publisher responses
and outages can also differ between runs.

| Wording and runtime | Correct answers | Correct controls | Consistent cached repeats |
| --- | ---: | ---: | ---: |
| [Transfer, first attempt](first-wording.json) · b18bcb8 | 76/100 | 33/40 | 76/76 |
| [Transfer, replay](transfer-replay.json) · dc39ee6 | 95/100 | 40/40 | 95/95 |
| [Validation, first attempt](validation-first.json) · 58676c7 | 89/100 | 39/40 | 88/89 |
| [Validation, replay](validation-replay.json) · 0381c7a | 93/100 | 40/40 | 92/93 |
| [Validation after the station change](verified-replay.json) · 6d799e3 | 92/100 | 40/40 | 92/92 |
| [Publication, first attempt](publication-first.json) · 9dc6790 | 85/100 | 35/40 | 85/85 |
| [Publication, replay](publication-replay.json) · 40d9cab | 97/100 | 39/40 | 97/97 |

Build identifiers above refer to local development revisions. The receipts
contain the suite hashes and all failed cases as well as successes.

Only complete answers that match the required facts on the selected records
count. The control questions test clarification or unsupported requests and
never count as answered research questions. No control reached a publisher.
The target also requires at least 38 correct controls, no invalid citations
and no failed repeat checks. A real citation may still name the wrong subject.

The first validation replay failed the repeat check. The exact Swiss station
lookup timed out, a shorter query returned the expected station, then the
repeat contacted the publisher again. The selected ID stayed the same but
the evidence changed. The gateway now allows the same longer deadline as
Europe PMC by default. An explicit operator timeout still wins. In the follow-up both stations
returned in under a second. That confirms the reads and cache behavior on
that run, without establishing whether the higher deadline made a difference.

Eight questions still missed on that replay. Three concerned entertainment
or sports, two concerned banks, one asked for a postal location and one
asked for a book. A publication lookup also timed out. The follow-up met the
replay thresholds. The subsequent publication replay still missed one banking question, two
transport questions and a control. None of the three first attempts reached
the independent wording target.

These results measure one local deployment. No external comparison service
answered these questions. Use the [paired evaluation](../../comparison.md) for
recorded runs under matching conditions. No comparative cost, uptime or
accuracy advantage has been established.

## Reproduce

Use a fresh output directory. The first command reconstructs a panel using
the frozen text and original answer key. The second contacts public sources.
Select `transfer` or `publication` instead of `validation` for the other panels.

```sh
uv run --frozen python scripts/acceptance/rephrase.py validation --output .live/validation
uv run --frozen python scripts/acceptance/questions.py --suite .live/validation --warm --output .live/results.json
```

For specialist checks start `uv run --frozen pergamon serve` in a fresh
process. In another terminal run the appropriate group. The SEC group
requires `PERGAMON_CONTACT_EMAIL` on the server.

```sh
uv run --frozen python scripts/acceptance/additions.py --group library --output library.json
uv run --frozen python scripts/acceptance/additions.py --group sec --output filings.json
```

The [receipt tests](../../../tests/test_release_evidence.py) rebuild the
questions, check the suite hashes, recompute aggregates and check repeat
identity offline. They cannot establish current publisher availability.
