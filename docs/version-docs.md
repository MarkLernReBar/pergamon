# Version-specific documentation

Provider `version-docs` answers one question: what is the official documentation URL for this release of this library, and was that page really published? It does no search. Every request is built from a validated slug on a fixed host list: `readthedocs.org` (API), `*.readthedocs.io` (the published page) and `docs.python.org`. No key is needed.

## Capabilities

| Capability | Input | Returns |
| --- | --- | --- |
| `readthedocs.resolve` | `project` (slug), `version` | The built documentation URL for that release, with project and version fields. |
| `readthedocs.versions` | `project`, `limit`, `cursor` | Active, built, public versions of the project, paged by offset. |
| `python.resolve` | `version` (`3.12`, `dev`), optional `module` | The docs.python.org page for that minor release or standard library module. |

`readthedocs.resolve` tries the version as given, then with the `v` prefix added or removed, so `2.9.1` finds the tag `v2.9.1`. `latest` and `stable` are used as written.

## What is verified

Read the Docs, from the v3 API plus one page fetch:
- the version slug matches the one returned, and the version is `active`, `built` and `public`;
- the documentation host is exactly `<project>.readthedocs.io`;
- the published page answers HTTP 200, and its title is reported.

A version that exists but is not built or public is refused with `not_found`. The Read the Docs API lists many tags whose docs were never built (for example `requests` `v2.31.0`), and their URLs would be dead. The error points to `readthedocs.versions`.

Python, from the page itself: the release stated in the title (`3.12.16`), the `Last updated on` stamp and the `Last-Modified` header.

Every result has `evidence.retrieved_at`, taken from the upstream `Date` header, so the answer is dated. The result is also returned as a `document` primitive with `document_type: versioned-documentation`.

## Examples

```sh
pergamon call version-docs readthedocs.resolve --options '{"project":"requests","version":"2.9.1"}'
pergamon call version-docs readthedocs.versions --options '{"project":"requests","limit":10}'
pergamon call version-docs python.resolve --options '{"version":"3.12","module":"json"}'
```

Verified live on 2026-12-13: `requests` `2.9.1` resolved to `https://requests.readthedocs.io/en/v2.9.1/` (tag `v2.9.1`, commit `1108058626450b863d154bb74d669754b480caa4`, page title "Requests: HTTP for Humans — Requests 2.9.1 documentation"). `python.resolve` for `3.12` `json` returned release `3.12.16`, `Last-Modified` 2026-12-09T14:34:15Z. `requests` `2.31.0` is refused: the version is neither active nor built.

## Limits

- Read the Docs throttles the public API after a few quick requests. A 429 is returned as `rate_limited`, not retried. One `readthedocs.resolve` costs up to four requests (project, two version spellings, page).
- `readthedocs.versions` leaves out versions the project marked hidden (for example `requests` `v1.0.4`), so a page can hold fewer rows than `limit`. `readthedocs.resolve` still resolves a hidden version that is built and public.
- Projects on custom domains are not supported; only `<project>.readthedocs.io` pages are fetched.
- Only Read the Docs and docs.python.org are covered. Other documentation hosts are not guessed.
- Documentation content keeps the licence of its project. This provider returns locations and build metadata, not page text.
