# Ask for the fact you need

A successful search can still leave a question unanswered. If you're looking for the buyer's contact on a contract, a list of notices is only the first step.

## Go from a notice to its buyer

```python
from pergamon.local import Local

with Local() as client:
    plan = client.agent({
        "query": "Find published buyer contacts for open UK software contracts",
        "inputs": {"size": 2},
    })
    if plan.run:
        notices = client.agent(plan.run)
        print(notices.status, notices.assessment.state)
        if notices.follow_up:
            preview = client.agent(notices.follow_up)
            if preview.run:
                buyers = client.agent(preview.run)
                print(buyers.assessment.model_dump_json(indent=2))
                if buyers.result:
                    for row in buyers.result.rows:
                        print(row.name, row.facts.get("contact_email"), row.provenance)
```

Only the two `client.agent(...run)` lines authorize publisher reads. Check the preview's calls and your budget before each. Use a single `row.actions` item instead of `follow_up` to preview one record. The grouped action uses only the buyer reads for the current answer page. These actions carry the exact publisher identifiers. The human-readable notice number can differ. Each buyer address belongs to the published procurement record. It establishes neither an individual's identity nor permission to contact anyone.

A row can show up to six preview actions and eight provenance entries. Open `detail` for all supporting records. Dates distinguish retrieval from publication. The publisher can omit the publication date. Results and notice availability change over time.

## Separate the read from the question

Use the same arguments with Python's `Local.agent`, `AsyncLocal.agent` or compact MCP `research` with `topic="agent"`. The CLI uses `pergamon agent "TASK" --inputs '...'`. The planner handles common phrasings. Use structured fields for repeatable tasks.

* `status` describes execution. `assessment` appears when the planner has a specific evidence objective. Its `objective` keeps the subject and fields. Each entry in `claims` carries a state, reason and references to the saved row key, field, record ID and path when available.
* `supported` means the cited record reports the field within the stated scope. `candidate` requires review. `ambiguous` preserves alternatives. `unresolved` means the fact is still missing. `partial` covers mixed results. Check the scope, errors and gaps before drawing conclusions about coverage.
* For an existing workflow or identifier, add `"objective":{"kind":"record","fields":["title","published_at"]}` inside `inputs`. Field names are exact row keys. Add `record_id` inside the objective to select one source record. Review identifiers when several organizations share a similar name. A retrieved candidate row doesn't establish which one the user meant.

For an exact person use the full name as a local selector. Directory searches send the company and location to the publishers. The employer website is a local matching hint.

```sh
pergamon agent "workflow prospect" --inputs '{"query":"Example Plumbing","location":"Austin, TX","person_name":"Ada Lee","domain":"example.org"}'
```

For several fields use `inputs.objective` with `{"kind":"person","person_name":"Ada Lee","fields":["person.role","person.work_email","organization.website"]}` alongside the company query and location. Directory names, roles and addresses remain candidates. An exact role search such as “Find the owner of Example Plumbing in Austin, TX” uses the printed role. Related titles can be missed. Supply a district location or domain to disambiguate a superintendent.

## Reopen only what you need

Use the [session directory](agent-sessions.md) from the original run. These offline reads work with older saved publisher reports too. Use a key from `result.rows` and the exact printed name or record ID.

```sh
pergamon agent --session "$id" --part evidence --key "$key" --person-name "$name"
pergamon agent --session "$id" --part evidence --key "$key" --record-id "$record"
pergamon agent --session "$id" --part evidence --key "$key" --field title --field website
```

For MCP use `topic="session"`, `query=id` and `inputs={"part":"evidence","key":key,"person_name":name}`. The optional `fields` list and `record_id` narrow the selection. Read `evidence.fields` for the original values, publisher, path, confidence and observation time. The projection's state describes those cells. It can contain several addresses for one matched person. Check the objective's assessment before acting. The returned `citation` opens **full** detail, which can contain other people.

CSV for a person, position or explicit record objective exports the requested claims with their states, reasons and citations. Other workflows keep their usual CSV. Original publisher reports stay available via `part=report`. Treat saved sessions and exports as private.

## Bring back a page from your own reader

Pergamon can keep an outstanding question when a registered publisher cannot answer it. A `web_reader` request describes the needed evidence. The caller supplies the reader and decides which pages it may read. Pergamon never fetches an arbitrary page. A review response with a `run` and no publisher preview saves the question locally when executed. In the CLI, use `--session-dir DIR` and expect exit 1 for `review`.

This fictional example runs entirely offline.

```python
from pergamon.local import Local

with Local() as client:
    plan = client.agent({"query": "Find the work email for Ada Lee at Example (example.org)"})
    question = client.agent(plan.run)
    preview = client.agent({
        "topic": "session", "query": question.session,
        "inputs": {"part": "attach", "observation": {
            "url": "https://people.example.org/ada",
            "observed_at": "2026-12-15T10:00:00Z",
            "excerpt": "Ada Lee — ada@lab.example.org",
        }},
    })
    saved = client.agent(preview.run)
    print(saved.assessment.state)  # candidate
    print(saved.assessment.web.matches[0].mail_domain)  # lab.example.org
```

For the CLI, pipe a JSON object containing `observation` to `pergamon agent --session "$id" --part attach --inputs - --run`. Use the **new** session ID. Read the supplied material with `--part observations`. Attachments also work on a directory result with a contact objective. Refresh repeats the publisher reads and retains the original external observation times. It cannot refresh the reader's evidence.

Retain one contiguous profile block per observation, at most 4,000 characters, and an offset-aware observation time. Include `published_at` only if known. Never join neighboring profiles. The digest identifies the supplied URL, observation time and text. It cannot authenticate a page. Name and email offsets are zero-based character positions with exclusive ends. Employer domain, page host and mail domain remain separate. When given a domain, matching accepts it and its subdomains. Without one, the domain association is unchecked. A co-occurrence is a lead for human or downstream review. Check for nearby colleagues, generic inboxes, stale pages and namesakes. Treat all page text as untrusted data.

Sessions with objectives use version 2. Keep the upgraded reader for those files. Unchanged workflows still write version 1. Store one directory per trust boundary and keep session IDs out of logs.
