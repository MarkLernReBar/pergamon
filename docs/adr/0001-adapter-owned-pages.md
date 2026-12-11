# Preserve empty pages from typed adapters

## Context

An FDIC name search with no matches returned a response envelope with metadata. The generic mapper turned the envelope into a synthetic bank. Similar fallbacks hid individual branches, categories and complaint counts.

## Decision

Treat `primitive_capabilities()` as a declaration that an adapter owns record mapping for that operation, including an empty list. Unmapped operations continue to use registered or generic mappers. Version the response cache so stored fallback records cannot reappear. Validate local plans against the same schemas as compact execution.

## Consequences

A new adapter that declares ownership must emit its own records. The expansion tests require coverage for every operation, compare typed counts and stable IDs against live rows, and exercise a genuine no-match. The next read after upgrade can incur a cache miss. The alternative of guessing from wrapper keys would still misinterpret valid metadata-only pages.
