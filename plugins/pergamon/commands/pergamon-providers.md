---
description: Find executable tools by task and show options, source restrictions and missing settings
allowed-tools: mcp__plugin_pergamon_pergamon__search_capabilities, mcp__plugin_pergamon_pergamon__get_provider, mcp__plugin_pergamon_pergamon__search_catalog, mcp__plugin_pergamon_pergamon__read_records
---

Use `search_capabilities` for $ARGUMENTS. Inspect required inputs, configured aliases and
`configuration_error`. Use `get_provider` for attribution and terms. Check a concrete call
locally with `read_records` and `preview: true`. Show the best applicable operation and
the inputs it still needs. Do not execute a live search for a discovery-only request.
If nothing fits, distinguish planned or excluded catalog entries from executable tools.
