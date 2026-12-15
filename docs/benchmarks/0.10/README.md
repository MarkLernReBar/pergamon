# Public-record checks on December 15, 2026

These are dated integration checks. Live responses and documents may change. For the earlier guided record-selection evaluation, see [0.9](../0.9/README.md).

## Texas internet requests

We ran `erate` for Texas, FY 2027, with a certification window of December 8–14, 2026. At a limit of 20, two pages returned 30 distinct applications, 56 distinct prior-year funded requests and 54 distinct attachment links across 20 applications. The [public example](../../assets/fieldwork.json) keeps applicants without earlier funding. Sum the prior pre-discount costs **once per funding request number**. The $2,312,894.40 total describes earlier filings. It cannot establish a payment, a buyer's budget or the value of a future award.

The [narrower recipe](../../recipes/texas-internet.json) reads the December 11 page and follows Klein ISD's nine attachments. Two original documents give January 15, 2027 as the proposal date. See [the solicitation, page 3](https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/23058249-Bid%20Solicitation.pdf#page=3) and [the scope, page 1](https://publicdata.usac.org/EPC/Prd/Form470/270000466/141269/23058250-Klein%20ISD%20IA%20and%20Bundled%20Transport%20Scope%20of%20Work%20KCHS%20Final.pdf#page=1). The January 8 allowable contract date concerns signing. Check the district's latest amendments. One other applicant in the same window lacked a matching prior funded record, so the run was partial.

## Evidence on demand

The first 20 applications and their linked rows yielded 102 rows. In the compact MCP server, the full result used 369,361 bytes of compact UTF-8 JSON. The five-row brief used 20,387 bytes. Both sizes exclude transport framing. We fetched the next five rows from held evidence, exported the cited table and refreshed the workflow. All 102 rows were unchanged in that short interval. These sizes apply to this particular run and do not measure model tokens or time saved.

## Company evidence

The [company recipe](../../recipes/company-identity.json) followed the LEI on [Wikidata Q2283](https://www.wikidata.org/wiki/Q2283) to [GLEIF](https://api.gleif.org/api/v1/lei-records/INR2EJN1ERAN0W5ZP974). The identifier and normalized company name agreed. The result establishes a link for that record pair only.

[Workflow checks](workflows.json) cover four updated examples. Each validates a preview with zero outbound reads, the publisher requests, a CSV export with per-field citations and a fresh comparison. Three retain explicit qualifications. The Texas license and taxpayer searches lack a shared identifier. The Florida storm reports describe a state rather than the individual property. The screening name search had no match, which cannot establish clearance. Historical reports remain under their original versions.
