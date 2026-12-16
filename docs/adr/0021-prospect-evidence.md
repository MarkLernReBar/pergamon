# 0021 · Relate directory listings at the business site

## Context

An Austin business had different phone numbers at the same street address. Several branches of a chain shared a domain. A Chicago license and a directory entry carried the same business name at different addresses. Joining on any one field would misattribute evidence.

## Decision

Keep the existing register-based legal identity rules separate. The prospect workflow compares each listing to every other listing in its group. Require compatible names, site evidence and no conflicting locations. Retain the publisher, record and path for each field. Omit a disputed common phone or website and keep the alternatives in the conflict evidence.

Use a Chicago city account number to link public principals to an event. A directory lookup remains a separate action. A local batch can compare the licensed street with each returned site while preserving the original event key. A failed search cannot erase an event.

## Consequences

This can leave a real business split across multiple records. People and directory estimates remain publisher claims. A city license supplies a date and a place to investigate. Inferring a buying decision or attributing the business to a particular legal operator requires additional evidence.

## Alternatives

Choosing the highest ranked listing would conceal ambiguity. Automatically sending every license to three directories would multiply network reads and disclose a full list before the user had reviewed it. Local preview keeps the decision with the caller.
