# Identify each locality when a postal code covers several places

## Context

The Belgian postcode 1800 returned two localities and Australian postcode
2000 returned six. Each place had the same country and postal-code key.
This dropped matches during selection and left two different titles attached
to a single citation. The report validator rejected the result.

## Decision

Keep the existing identifier for a unique postal code in a response.
When a key repeats, append a digest of the locality name, state code and
state name. Include coordinates in a second digest only if that combination
still repeats. Keep the actual code under `identifiers.postal_code`.
Expire older cached postal responses. For weather, require a specific place
before using coordinates from a shared code, even when the caller limits
the display to one row.

## Alternatives and consequences

A position in the returned list would change identity when the publisher
reorders results. A coordinate in every key would turn ordinary geographic
corrections into apparent new localities. The chosen key is stable under
reordering and coordinate corrections for separately named places.
A rename, a transition between unique and shared codes or changes to
otherwise identical localities can produce new keys on refresh. Keep the
prior snapshot for comparison. A missing row in a bounded result remains
unobserved. Use the postal code to group results, and the row key to cite
a single place.
