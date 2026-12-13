# 0016. Share reviewed inputs and keep search results distinct

## Context

A generic watchlist accepts calls to many sources. A reader starting with a real question still has to choose compatible operations and fill in their identifiers. Adding specific tasks also produced duplicate search results. For example, both the economic data card and the monthly unemployment card opened the same rate series.

## Decision

Publish reviewed inputs with a stable gallery ID and a short statement of scope. Reuse the portable recipe contract and the existing workflow editor. A shared URL contains only the ID. Preview stays local. The user chooses when to run a request on their own gateway.

Keep every task in the unfiltered directory. For a search, show each provider and operation once in the selected category. The best matching task supplies the link. Apply the same rule to literal matches and suggested tasks.

## Consequences

Authors can contribute a watchlist without introducing a new workflow or service. The check records a hash of the validated inputs and verifies the CSV citations. Keep published examples reproducible. Changes to the source data can still change the answers. The same operation can appear under different categories, so category counts need not add up to the overall search count.

## Alternatives

Embedding every input in a URL would expose the values in browser history. Hosting a shared execution service would require a new data handling policy. Hiding an operation from all but one task would make it harder to find through other categories.
