# How an answer says what it knows

This page names the fields that keep a fact apart from a guess. It holds for `execute`, the command
line, HTTP, MCP and the Python client. Every field is optional for a reader. Older clients can ignore
those they do not know.

## Is the answer whole?

| You see | It means |
| --- | --- |
| `success: true`, rows | The source has these records |
| `success: true`, no rows, `partial: false`, `provenance.failed_reads: 0` | The source was read and holds no fitting record. That does not make a claim false. For `company-site`, read `data.status` first: only `no_statement_found` and `no_sign_found` mean that the pages were read. `script_only`, `partly_read`, `refused` and the like mean that they were not |
| `partial: true`, always with `failed_reads` above 0 | A part could not be read now. What is here is good. What is missing is unknown. The answer is not kept, so a later call can complete it. A large file that lacks one part can be held for up to five minutes before it is asked for again. A search that reaches dates that need a missing setting is partial too, and its note names the setting. That holds for OSHA inspections before 2016 and for the newest weeks of the fleet register. `provenance.retry_helps` is then false and `retry_calls` leaves the call out, because the same call cannot bring that part |
| `error.code: provider_not_configured` | A setting is missing. The message names it |
| `error.code: upstream_rate_limited`, `upstream_error` or `deadline_exceeded` | The source gave no answer that could be read. A notice or a reply without the expected list or record is an error too, and never an empty answer. `retryable` and `retry_after_seconds` say what to do |
| `error.code: not_found` | The source has no record with this ID |
| `page.next_cursor` | More rows exist. Pass it on to read them |
| `page.total` | All rows that the source matched, before any judgement of yours. `null` means unknown |

In `industry-directories`, rows that were read well stay when only their count failed. The answer is
then `partial` and is not kept. A count that is too slow is no failure. `publisher_total` is missing, a
note says so, and the answer is kept. Rows with none of the columns that were asked for are an error,
not an empty answer.

`read_records` says the same with `status`, `incomplete`, `limitations` and `retry_calls`.
`failed_reads` is a floor. More reads can have failed.

`not_shown` names the fields that a shortened record leaves out, also those that only its row has. A
field that stands beside the rows is named only if the limitations mention it. `execute` with the same
options returns them. A row of a saved answer has `not_shown` too, and `part=detail` with its key
returns those.

## Four dates

| Date | Where |
| --- | --- |
| When the fact was observed or filed | In the row, for example `counts_filed`, `as_of`, `effective_date` |
| When the publisher wrote or loaded the row | In the row or beside the rows, for example `row_updated_at` and `tables_updated`. `updated_at` on a record can be the day of the whole table. In `state-company-registers` it always is |
| When Pergamon read the publisher | `provenance.fetched_at`. A reply such as "no such record" or "refused" counts as a read. A cache hit or a failed attempt never moves the time of held data. An answer that only says that the publisher could not be read has the time of the answer |
| When the oldest file behind the answer was read | `provenance.oldest_read_at` |

A watch adds `attempted_at` and `confirmed_at`. Only a run that read every source whole moves the
second one.

A read with `cache_ttl_seconds` 0 drops the older kept answer and does not keep its own. The next call
asks the publisher again. A source that holds a whole file asks again only when that file is due, and
`oldest_read_at` shows its age.

## Who and where

- `id` and `identifiers` hold the publisher's own IDs. A name alone is a candidate, and `name_match`
  says how near it is.
- `provenance.source_urls` point to the publisher. `url` is the page of the record. In `hotel-operators`
  and `all-the-places` that is the page of the place itself.
- `website` is a site of the organization itself. `web_page` is a page about it on a social network, a
  review site or a directory. The front page of such a site is `website` only for the company with
  its name. `website_text` keeps the printed text when it is anything but one plain address, such as
  two sites or an address with a space in it. All three are null for `N/A`, `None` and `-`.
- That rule holds for `fdic-banks`, `ncua-credit-unions` (its text is in `website_as_published`),
  `brreg-enhetsregisteret`, `finland-prh`, `ror`, `uk-findthatcharity`, `sam-gov`, `nonprofit-filings`,
  `hrsa-health-centers`, the colleges of `us-schools`, `ip-company`, `hotel-operators`,
  `all-the-places`, `allbiz`, `bbb`, `yellowpages` and, as `buyer_website`, `buyer_web_page` and
  `buyer_website_text`, for `uk-find-a-tender`. `industry-directories` gives `website` and `web_page` by
  the same rule, without `website_text`. Other sources give `website` as their publisher prints it, and
  it can be a social page there.
- `possible_matches`, `other_listings` and `candidates` name records that may be the same company.
  They stay apart.
- `from_other_lists` lends a phone, email, website or address that only another list has. It is strict
  about branches. When the rows of one company in a city show two streets or two local phones, a shared
  website does not tell which branch a row is about. A phone that stands at two streets does not either.
  Then no phone, email or address is lent on that sign alone. The cost is that a company with one
  address and two phone lines can lose a right fact here. Nothing is hidden: `possible_matches` still
  names the other listing, and that listing shows the fact.

## What a number counts

| Source | Read these together |
| --- | --- |
| `fmcsa-fleets` | `equipment.<kind>.owned`, `term_leased` and `trip_leased`. Null is unknown. `power_units` mixes trucks, tractors, buses, vans and limousines, owned and leased. Never use it for trucks when `straight_trucks` is null. `measures_not_given` names what a source cannot tell. `min_owned_straight_trucks` compares owned straight trucks only |
| `company-site` `claims.read` | `low`, `high`, `comparison`, `unit`, `relation`, `scope`, `as_of`, `status`, `quote` and `page_url` (`url` in a record). `relation` is set only when a plain sentence says that the company owns, leases or manages the whole number, such as "we own 28 trucks" or "28 company-owned trucks". `owned and leased` means that the number counts both, and the page does not say how many of each. `as_of` is set only when the date and the number stand in one plain statement. Null means not stated and never no, so read `quote`. A number of a parent, sister company or subsidiary is a row with status `mentions` and gives no record. A company that counts its subsidiaries with itself keeps its number. `disagreements` keeps both values, and `disagrees_with` in a record names the other one |
| `rental-managers` | `role`, `count_is`, `units_in_register`, `units_missing_for`, `units_are_for`, `assisted_units` and `register` |
| `hrsa-health-centers` | `clinics` are active sites. `patients` and `physicians_fte` are other facts of another year |
| `industry-directories` | `size` and the `limits` of the list. `size.power_units` counts trucks, tractors, buses, vans and limousines together, owned and leased. `size.trucks` beside it is its older name with the same number, and `size_note` says so. A list with its own truck count gives `size.trucks` without `size.power_units`. A need for trucks is checked on `size.power_units` where a list has that, and a note names those lists. `size.revenue` has no currency from the publisher, and `size.sales_usd` is its older name. In `ga-atlanta-largest-employers`, `facts.revenue_2024` is as published, because its column names no unit and rows seem to mix units. Its staff sizes count full time workers only |
| `fr-recherche-entreprises` | `status` is the state of the company in the register. It does not say that a site is open. Read `establishments_open` and `head_office_status` with it |
| `brreg-enhetsregisteret` | `status` registered can stand beside `winding_up`, `forced_dissolution` or `deleted_on`. Read `status_note` with it |
| `cpsc` | `units_as_printed` is the published text and `units` a number only when that text is clear. It can be a rounded one, as in "About 56,300". The name of a retailer in `firms` can hold the time and price of the sale. When a recall names several products, `units_by_product` gives the text of each, with null for a product without one. `firms` gives each firm with its role |
| `wordpress-plugins` | `active_installs` is a rounded floor, and `installs_band` says so. Null means that WordPress.org gave no number. `total_installs` is null when one plugin of the maker has none |
| `business-licenses` | `license_status` with `status_label`, `expiration_date` and `in_force`. A license that was issued can have ended |

`over 20` is not `at least 20`. A range is not turned into a middle value. A number for one office is
`part`, and one for a whole brand is `brand_total`.

## Changes for callers of an earlier version

Every operation and option of earlier versions still works, except as listed here. Eight older IDs
answer through the current readers: `business-licenses:trade_licenses.search`,
`iapd:advisers.search`, `iapd:advisers.funds`, `layoff-notices:notices.search`,
`layoff-notices:states.list`, `osha-enforcement:inspections.search`,
`osha-enforcement:inspections.get` and `sec:companies.by_revenue`.

These values changed because the source did not support the old ones.

- `fmcsa-fleets` `straight_trucks` held all trucks. That number is now in `total_trucks`.
  `straight_trucks` is the sum of the filed straight trucks, or null.
- `website` no longer holds a social, review or directory page in the sources named under 'Who and
  where'. See `web_page` and `website_text`.
- `osha-violations` counts are null, not 0, where no violation row was found.
- `food-plant-inspections` `recall_reason` is filled only for a firm with the plant's name in its city.
- `rental-managers` records with `role=owner` name the company in `owner`. Data rows hold `owner` and
  `manager`.
- `state-ucc-liens` gives one record per lien. Without a state, `offset` plus `limit` ends at 200.
- `state-company-registers` records no longer give the day a company was formed as `published_at`. See
  `registered`. `updated_at` is the day on which the state last changed the whole table, not the row.
- `state-ucc-liens` gives New York's own code in `filing_type` and its words in `filing_type_name`.
- `fmcsa-fleets` `active` and `hazmat` are null for a blank cell, not false. A local copy of the fleet
  register made by an earlier version needs a new import.
- `food-plant-inspections` gives `recalls` and `recall_count` null and `recalls_checked` false when
  recalls could not be read or were not looked up.
- `industry-directories` `size.trucks` held power units in the lists made from the federal fleet
  register. That number is now in `size.power_units`. `size.sales_usd` is now `size.revenue` in the
  lists that name no currency. For one release line `execute` gives both names, in the rows and in
  `primitives`, where `older_sizes` names the old ones. `read_records` gives the new names only. The old
  names still work in `needs`.
- `industry-directories` `size.revenue_2024` of `ga-atlanta-largest-employers` is now
  `facts.revenue_2024`, as published text, and no longer in `size`. The old name still works in `needs`
  for one release line.
- `wordpress-plugins` counts are null, not 0, where the publisher gives none.
- `job-ad-tools` `boards.find` counts a home page or a linked careers page that could not be read as a
  failed read and names it in `note`, if nothing else was found. `tools.mentioned` then gives
  `upstream_error`, not `not_found`, unless the site names another hiring system. If a board or another
  hiring system was found all the same, the unread page is not always counted as a failed read, and the
  note does not always name it. Careers pages left over at the page limit are named in `note` and are no
  failed read.
- `job-ad-tools` `tools.mentioned` gives `ads_open` null when the board shows a full page and no count.
- `all-the-places` `brands.changes` is an error when the file of one crawl is missing, too large or
  holds none of the places that the crawl counted. In `locations.search` and `brands.counts` a file
  without its counted places is a failed read.
- `form5500-services` and `employer-registers` give an error that can be retried when the files of the
  newest plan year or the year before are missing.
- A reply without the expected list or record is an error and not an empty answer. `web-tech` does the
  same for a homepage that sends only JSON and shows no known tool.
- A question such as "Find roofers in Dayton, OH with at least 20 trucks" no longer starts a directory
  search that ignores the trucks. The plan names the condition that the directories cannot check.
- `company-site` reads "20 or more" as `low` 20, `high` null and `bound` "at least".
- `company-site` no longer states the number, the founding year or the certificate of a parent, sister
  company or subsidiary as the company's own when the sentence names that company as the holder. The row
  stays with status `mentions`.
- `rental-managers` `managers.properties` refuses `zip_code` for `new-orleans-short-term-rentals`.
- `texas-tdlr-licenses` `detail_url` is a full address. `warn-notices` `source_url` is the page of the
  state.
- `sec-revenue-screens` has no fixed default for `year`. Record IDs of `cms-hospital-affiliations` and
  the wording of `license_type` for asbestos licenses differ.
- An answer with a failed read is `partial`, also where the source did not say so before. A partial
  answer is never cached.

## The cases that tests cover

Tests whose names hold `x1` to `x8` protect these rules.

| Case | The rule |
| --- | --- |
| X1 | A business with a city and a registration ID but no website stays in the results |
| X2 | Same names, branches, repeats and another order never join two companies or split one |
| X3 | Vehicle kinds, owned or leased, and limits such as 19, 20, over 20 and at least 20 stay apart. Unknown is not zero |
| X4 | Two counts with another date, unit or scope are both kept |
| X5 | Empty, failed, malformed, not set up and partly answered look different, and recovery works on the same call |
| X6 | A record on the second page can be reached, and a bounded scan says that it is bounded |
| X7 | Fresh, changed, withdrawn and unreachable records keep the time of their real read |
| X8 | Listings, units owned, units managed and units of one branch are different facts |
