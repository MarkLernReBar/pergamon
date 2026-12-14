# Check a question before selecting a source

## Context

In the [first agent selection trial](../benchmarks/0.6/agent-records.json), agents
sometimes chose a register or storefront that the user had left unspecified.
A source can accept an identifier even when it belongs to a different register.
A ranked match and a valid input schema cannot settle that choice.

## Decision

Let callers opt into the existing local interpretation for one plan with
`as_question: true` or `pergamon plan --ask`. Return a typed `question_status`.
For an explicit clarification or unsupported request, omit unrelated suggestions.
When the interpreter cannot decide, return `review` and leave source discovery
to the calling agent. Keep operator configuration separate from missing facts.

## Consequences

An agent can check a question without turning on automated research, running
a language model or making a network request. Explicit calls and identifiers
retain their precedence. Plain plans continue to work as before. A ready plan
validates inputs only. The agent still checks whether the source covers the
question and whether the record identifies the right subject.

## Alternatives

Turning on automated research for everyone would change the server's exposed
operations. Inferring the decision from guidance text would make clients depend
on wording. Both would make an offline check harder to use.
