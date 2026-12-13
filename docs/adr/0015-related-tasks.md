# 0015. Suggest related tasks when a question has no literal match

## Context

The public directory required every search term to match the same task and
operation. A question about the weather in a particular place often returned
no tasks because that place belonged in a request parameter. Accepting any
overlapping word also caused errors. Hotel rates surfaced currency exchange.

## Decision

Keep the existing publisher and literal searches first. When both miss,
look for task subjects in the question. Use the optional `subjects` field in
the authored task directory, with title words as the default. Give less weight
to common words and favor the requested inputs over words in the description.
When a question names a resource before a qualifier, prefer that resource.
For example, a search for papers about inflation should suggest paper searches.
Count words shared by the publisher and description once and collapse duplicate
suggestions that open the same operation.
Display the proposed operation's scope and label these results as related.
Queries stay in the browser. Opening a result uses the existing operation link.

## Consequences

Contributors can distinguish a task's subject from incidental search terms.
An operation may cover only part of a question. Choosing the record and checking
the answer still require a read from the source. The agent API remains separate.

## Alternatives

Sending queries to a hosted search service would change the privacy and
deployment model of the static site. Requiring exact keywords left ordinary
questions without a way into the directory.
