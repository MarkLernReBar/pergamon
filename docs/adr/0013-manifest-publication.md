# Let a reviewed manifest publish itself

## Context

A keyless JSON source can be a single manifest, loaded automatically. Showing it
in the explorer still took four Python and data edits. A contributor added a
live case in `scripts/live_verify.py`, a category in `GROUPS` in
`scripts/export_explorer.py`, an example when the case could not supply one, and
a provider id in the hand-edited `docs/assets/tasks.json`. Each edit was an
opportunity to miss one, and the check only reported the omission afterwards.

## Decision

A bundled manifest may carry an optional typed `publication` block: the id of an
existing task card and one example per capability. Loading the manifest
validates it. Every capability needs exactly one example, each example must
satisfy the capability's input schema, and a manifest with `auth` cannot publish.

The build reads these blocks from the manifests in the checkout and derives:
the live cases, the explorer examples, the explorer category (that of the task's
first provider) and the provider list of the task card.
`scripts/manifest_publication.py` holds these rules. The build fails when the
task does not exist, the provider already has a category or card, the task's
first provider has no category, or an example would replace an existing case.

The task cards are now authored in `scripts/tasks.source.json`.
`docs/assets/tasks.json` is generated from it plus the manifests by
`make catalog`, in the layout it already had. With no published manifest it is
byte-identical to the source. Providers added by hand edit the source instead
of the generated file. A test fails when the generated file is stale.

Manifests remain data. The block carries no code, URL or path, only a task id
and example options. Manifests are read only from the package, never installed
or fetched at runtime, and approval remains a code review of the file.

## Alternatives and consequences

Keeping `tasks.json` hand-edited would leave one data edit outside the
manifest, so a manifest could not be the whole contribution. Putting category
and card position in the manifest would let a contributor reorder or recategorize
existing providers, so a new provider appends to a card and inherits its
category. A separate registry file would add a second place to keep in step.

The authored task list now lives in two files that a contributor must not
confuse. The guide and the failing check name the one to edit. Only keyless
providers can publish this way, because a credential needs a case that reads
the operator's environment. Existing providers keep their current entries.
