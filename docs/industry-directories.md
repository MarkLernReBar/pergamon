# Industry directories

`industry-directories` reads lists of companies in one trade: license registers, association member
lists, certified firms and dealer lists. Every company comes back in one shape, whatever the
publisher's own columns are.

| Operation | Does |
| --- | --- |
| `directories.find` | Says which lists fit a trade and a place and what each one holds. Contacts nobody |
| `listings.search` | Reads companies from the lists that fit |
| `listings.get` | Reads one company again, with every fact its list gives |

```sh
pergamon call industry-directories directories.find --options '{"industry": "roofers", "place": "Colorado"}'
pergamon call industry-directories listings.search --options '{"industry": "electrical contractors", "place": "Portland, OR", "needs": ["phone"]}'
```

`directories.find` gives each list a status:

| Status | Means |
| --- | --- |
| `readable` | `listings.search` reads it |
| `elsewhere` | Another Pergamon source has the list. The reply holds the call |
| `not_built` | A known list that Pergamon does not read yet. Open its address |
| `script_only` | A known list that opens in a browser and holds nothing for a program. Open its address in a browser |
| `login`, `paid`, `blocked` | A known list behind a sign-in, a payment or a block |

`why_not_read` gives the reason. A list that was only seen in a search result says `opened: false`.

## What to check in a reply

- `website` is a site of the company. A page on a known social network, review site, marketplace or
  directory, or on the publisher's own site, is in `web_page`. It can be the only page the company has.
  A platform that Pergamon does not know can still be in `website`.
- `publisher` and `homepage` name who publishes the list and where. Cite them with the `id` of the row.
- `left_out` counts rows that did not fit. "no place on the row" means that the list prints no place
  there, so the firm may still be in your place.
- `limits` says what a list leaves out. Read it before you quote a total.
- `people_left_out` counts rows for people. They are never shown. A name in the order of a phone book,
  such as "Example, Jane A", counts as a person in every list.
- `trade_fit` appears when only a part of the words fits your trade. Check the `trades` there.
- `bought_data` marks rows that the publisher bought or copied from a data company. Trades, staff and
  sales are guesses there, so a law firm can stand under nursing homes. Registers come first.
- `possible_matches` names rows that may be the same company. They share a phone, a street, a website or
  a name in one city, and nothing speaks against it. They stand side by side, the fullest row first.
- `from_other_lists` shows a phone, website, email or address that the row itself lacks and another list of
  the same answer has. Both must give the same name and one phone, street or website. A name in one
  city is not enough, and if two lists give different values, none is shown. When a
  company shows two streets or two local phones in one city, a shared website alone lends no phone, email
  or address. Look at the rows in `possible_matches` then. `listing` names the row that says so and `matched_on` what the two rows share. Cite that row for the fact.
- `related_directories` names lists of a nearby trade, such as gyms for tennis clubs, a group of
  personal services that is called hair salons for cemeteries, or HVAC
  contractors for plumbers when a list of plumbers is there. They are not read. Pass one in `directories` to read it.
- When no list fits, or the lists that fit hold no such company, the reply says what comes closest.
  `closest` holds it, and in an error `details` does: other sources with the call for each, lists of a
  nearby trade, lists of the same trade in other places, known lists that are not read here with their
  web address, and general business directories for a US place. None of them was read. None proves that
  a company exists or not.
- One call reads ten lists at most. Lists of the exact trade come first, then lists with the facts in
  `needs`, then the closest place: a list of the city, then of the state, then of the country. For a
  whole country it is the other way around. For one state, lists of the whole country with fewer than
  1,000 firms come after the longer ones, and lists that are nearly all about another state are only
  named. After that, lists with a phone or website come first, then
  lists of a few trades, then long ones. Bought data comes after all registers that fit as well.
- Each list gives a share of the rows. A list with a phone or website gives twice as many as others.
- `lists_of_other_towns` names lists of this trade that are about towns too far from the one you asked
  for. They were not read. Name one in `directories` to read it anyway.
- `other_directories` names the lists that fit and were not read, best first. `would_add` says which of
  them give a phone or website. Pass their IDs in `directories`.
- `other_sources` names other Pergamon sources of the trade, with the call for each. They were not read.
- Lists are read side by side. After 15 seconds a slow list is left out if another list already has
  rows, and after 8 seconds if the others have enough rows for the whole answer. The rows you get then
  fill up from the good lists, and a note names the slow one. A publisher that was too slow gets 4 seconds
  in the next ten minutes. If no list has rows yet, they get up to 45 seconds. A large file goes on
  loading after that, so the next question can find it ready. Name that list alone, and it gets 150
  seconds. It stays in memory for 15 minutes.
- `complete` is true only when every fitting list was read to its end.
- No `publisher_total` means that the publisher gave no count, not in time, or that the count failed.
  The rows are still good.
- `row_updated_at` is when the portal last wrote the row. `table_updated_at` is when the map layer last
  changed. Neither is a day on which a fact was checked.
- One company can be in several lists, so do not add the counts together.

## Add a list

A directory is one JSON object. No code is needed. Put a list of entries in a new file:
`src/pergamon/data/industry_directories/NAME.json`. Any file name works except `elsewhere.json`.
Every ID must be unique across all files. Copy the closest entry that is already there:

| You have | Copy |
| --- | --- |
| A table on a Socrata portal | `ct-vehicle-dealers` in `vehicles.json` |
| A table that also lists people, or many trades | `co-professional-licenses` in `licensed_trades.json` |
| Codes, text dates or names in two columns | `ny-dmv-facilities` in `vehicles.json` |
| A WordPress site with GeoDirectory | `automotive-recyclers-association` in `member_lists.json` |
| A member directory on Wild Apricot | `cai-arizona-service-providers` in `associations.json` |
| A file whose address changes with every edition | `fl-cpa-firms` in `us_florida.json` |
| A PDF with a table or with cards | The examples under "PDF files" |
| An ordinary web page with cards | `canadian-association-of-movers` in `member_lists.json` |

The model is in `src/pergamon/providers/industry_directory_entries.py`. It refuses unknown fields,
so a typing mistake shows at once.

### Steps

1. Look at the source. Read its columns and the values of the type and status columns. For Socrata:
   `curl -A Pergamon/0.14 'https://HOST/api/views/ID.json'` and
   `https://HOST/resource/ID.json?$select=TYPE,count(*)&$group=TYPE&$order=count DESC`.
2. Decide which rows are current companies. This is the most important step. See `active`,
   `active_until` and `companies_only` below.
3. Write the entry.
4. Run the checker offline, then live, then with `--write`.
5. Run the checker with `--trades` and see if the count of each trade makes sense.

If a site answers 401, 403, 429, a login page or a challenge, stop. Put it in the catalog file with
the status `login` or `blocked` and the reason in `why`. Wait about two seconds between web pages.

### Dates that move

A fixed day or year in a filter is right today and wrong next year. The checker refuses one in
`active`, `active_words` and `not_words`. Write one of these instead, and each question fills in the day.

| Write | Becomes, on 5 March 2027 |
| --- | --- |
| `{today}`, `{today-365}`, `{today+30}` | `2027-03-05`, `2026-03-05`, `2027-04-04` |
| `{year}`, `{year-1}` | `2027`, `2026` |
| `{yy}`, `{yy-1}` | `27`, `26` |
| `{year-1:number}` | `2026` as a number, for a column that holds numbers |

They work inside a longer value, such as `{"column": "issued", "op": "gte", "value": "{today-1095}T00:00:00"}`.
When the publisher adds a full copy of its list with each edition, use `newest`. For a last valid day use
`active_until`.

### One worked example

```json
[
  {
    "id": "xx-contractors",
    "name": "Example State licensed contractors",
    "publisher": "Example State Contractors Board",
    "homepage": "https://data.example.gov/d/abcd-1234",
    "kind": "license_register",
    "country": "US",
    "regions": ["CO"],
    "industries": {
      "238210": {
        "words": ["electrical contractors", "electricians"],
        "where": {"license_type": "EC"}
      },
      "238220": {
        "words": ["plumbing contractors", "plumbers", "HVAC contractors"],
        "where": {"license_type": ["PC", "MC"], "trade": "*heating*"}
      }
    },
    "reader": "socrata",
    "base": "https://data.example.gov",
    "dataset": "abcd-1234",
    "key_column": ["license_type", "license_number"],
    "name_column": ["business_name", "business_name_2"],
    "trade_name_column": "dba",
    "columns": {
      "address.street": ["street_number", "street_name"],
      "address.city": "city",
      "address.region": "state",
      "address.postal_code": "zip",
      "county": {"source": ["county_code"], "values": {"01": "Adams", "02": "Boulder"}},
      "phone": {"source": ["phone"], "blank": ["0", "N/A"]},
      "license.number": "license_number",
      "license.type": "license_type",
      "license.status": "status",
      "license.expires": {"source": ["expires"], "date": "%m/%d/%Y"},
      "size.employees": "employee_count",
      "facts.bond_amount": "bond_amount"
    },
    "active": [{"column": "status", "op": "eq", "value": "Active"}],
    "active_until": {"source": ["expires"], "date": "%m/%d/%Y"},
    "companies_only": [{"column": "business_name", "op": "not_null"}],
    "always": ["name", "city", "license"],
    "license": "Public Domain",
    "limits": "No website or email. A firm with two licenses has two rows."
  }
]
```

### Fields

| Field | What it holds |
| --- | --- |
| `id` | Small letters, digits and hyphens. It becomes part of every listing ID, so never change it |
| `name`, `publisher`, `homepage` | Plain text, and the https page a person would open |
| `kind` | `license_register`, `government`, `association`, `certification`, `dealer_locator`, `partner_directory`, `marketplace`, `ranking`, `trade_publication`, `exhibitor_list` or `other` |
| `country` | One two-letter code, a list of them, or `WORLD` |
| `regions` | State or province codes. Leave out for a whole country. Needs exactly one country |
| `industries` | NAICS code to `words` and `where`. See below |
| `reader` | How the list is read. See the next table |
| `preset` | `geodirectory` or `wild_apricot` fills in the reader, key, name, columns and pages of that software. See "Presets" |
| `base` | The https address. Only its host is ever contacted |
| `dataset` | ID of the table. Tables need it. `table_file` and web pages have none |
| `key_column` | The publisher's own key, up to four columns. Together they must name one row. Each must be one unchanged column in a table |
| `name_column` | Company name |
| `trade_name_column` | Trade name on the same row. Leave out when a trade name has a row of its own |
| `columns` | Listing field to source column. See below |
| `active` | Filters that a current row passes. All must pass |
| `active_words` | Column to values, written as in `where`. A current row fits every column. Use it for text dates, such as `{"updated": ["*-{yy-1}", "*-{yy}"]}`. See "Dates that move" below |
| `not_words` | Column to values, written as in `where`. A row that fits one is left out, such as `{"name": "* AUDIT$"}`. A blank cell stays in. Not for `data_fair` |
| `active_until` | Column with the last valid day. Rows that ended are left out |
| `active_from` | Column with the first valid day. Later rows are not current yet |
| `newest` | Column such as `export_date`. Only its newest value is current. If the newest copy holds less than 60% of the rows of one of the two copies before it, that fuller copy is read, because a new year often starts with a few rows. Socrata, CKAN with SQL, `arcgis` and `data_fair` |
| `repeats` | `true` when one company has several rows. Then companies are counted, not rows. Socrata, CKAN with SQL, `table_file`, `arcgis` with one key column, and a web list on one page, such as one with a row for each member of staff. There use the company name as `key_column` |
| `companies_only` | Filters that a company row passes. Other rows are people. They are counted, never shown |
| `company_words` | Column to values, written as in `where`. A company row fits at least one, such as `{"name": ["*LLC*", "*Inc*"]}`. Mind surnames: `* CO*` fits Cole, `*SHOP*` fits Bishop and `*HOME*` fits Homer. Write `* CO$`, `* SHOP*` and `* HOMES*` |
| `person_if_same` | Two columns, such as holder and contact. A row with the same text in both is a person. Not for `dkan`, `opendatasoft` and `data_fair` |
| `only_trades` | `true` hides rows outside every trade. A site that lists companies only for a chosen trade is read trade by trade |
| `cities` | Cities that the list covers when it has no city column. Needs exactly one region |
| `mostly` | States that nearly all firms of the list are in, such as `["NH"]`, when a few are from elsewhere and `regions` would be wrong. For another state the list is read only when no other list fits |
| `area` | Towns or counties that the list is about, such as `["Tucson"]` or `["San Diego County"]`. Needs exactly one region. It is read first for a town inside it and left out for a town far away. A town that nobody knows never counts as far. Leave it out when firms from the whole state are on the list, such as certified firms and vendors. `cities` says the same already. For Canada name towns, because its counties are not known here |
| `all_in` | `region` when every address on the list is in its one state, as with licensed nursing homes. Rows then show the state and the country. `country` and `city` work the same way. With `county`, only rows that give a county are in the state, as when the column is blank for firms from elsewhere. Leave it out when a firm from elsewhere can be on the list. A postal code in the US, Canada or Australia fills the state without it |
| `not_searchable` | Columns that the publisher cannot filter. They are checked here |
| `place_columns` | Only when place filters need other columns than `columns` has: `city`, `region`, `postal_code`, `county`, `country` |
| `pages`, `item` | Web pages only. See below |
| `always` | Facts every row must have. Listed by short name, such as `name`, `street`, `city`, `phone`, `license`. If more than half of the rows of an answer lack one, reading stops with an error, so leave out a fact that one trade of the list never has |
| `counted`, `counted_on` | Written by the checker. Never fill them by hand |
| `license` | License text from the table's own metadata. It is only shown as credit. Leave out when the table has none |
| `bought` | `true` when the publisher bought or copied the rows from a data company, such as business data with estimated staff and sales, Foursquare or Overture. Official registers then come first, and each row says that its trade is a guess |
| `limits` | One to three short sentences: what is missing and what a reader could get wrong |
| `sql` | `false` when a CKAN portal closed its SQL address |
| `delimiter`, `encoding`, `max_megabytes` | `table_file` only. The defaults are `,`, `utf-8-sig` and 30. The other encodings are `cp1252` and `utf-16`. 120 MB for one file is the most. A file over 5 MB keeps only the columns in use in memory |
| `quotes` | `table_file` only. `false` when a quote sign is a plain letter, as in many files with tabs. Else a name with one sign swallows the rows after it |
| `header` | `table_file` only. Names for the columns of a file without a line of names. A name over two lines in the file is written in the entry with one blank |
| `more_files` | `table_file` only. Up to 20 more files on the same host with the same columns |
| `file_host` | `table_file` only. A second host that the file address moves to |
| `every_sheet` | `table_file` only. `true` reads all sheets of an Excel file. They need the same columns. The default is the first sheet |
| `text_rows` | `table_file` only. For a text file or a web page that is running text. `row` is an expression with named groups that finds one company, and each group is a column, such as `(?P<name>.+)\\nLicense: (?P<number>\\d+)`. Spaces are single and blank lines are gone before it runs. `mark` is an expression for a text that stands once at every company, such as `^License:`. If the two do not fit equally often, the list fails and no company is lost in silence |
| `state_file` | `table_file` only. The address of the same file for one state, with `{region}` where its two letters go. It is read when a question names a state, which is faster than the national file in `base` |
| `in_zip` | `table_file` only. An expression for the name of the one file to read when a ZIP file holds several tables, such as `outlet.*\\.csv$` |
| `sheet` | `table_file` only. The name of the one sheet to read, such as `"All"`, when it is not the first |
| `newest_file` | `table_file` only. `base` is then the page that links to the file. `link` is an expression that finds the whole address of the link. When the address holds a date, put it in a group and give its format in `date`, such as `{"link": "/list-(\\d{8})\\.csv$", "date": "%Y%m%d"}`. The newest one is read. Without `date` it is the first link that fits. `text` is an expression for the words of the link, for addresses that are only a number. `count` reads several of the latest files, when each holds only its own month. Not with `more_files` |
| `file_request` | `table_file` only. The site makes the file when it is asked. `form` is posted to `base`, and `path` is where the JSON reply names the file, such as `{"form": {"type": "45"}, "path": "FileUri"}`. See "Files made on request" for a page with a form. With `form` alone the reply is the file itself |
| `box_files` | `table_file` only. `base` is the page of a public Box folder, and this expression fits the names of the files, such as `_Data\\d+\\.xls$`. All that fit are read |
| `pdf` | `table_file` only. See "PDF files" |

#### Filters

`active` and `companies_only` take `{"column", "op", "value"}`. The operations are `eq`, `ne`, `gt`,
`gte`, `lt`, `lte`, `in`, `contains`, `starts_with`, `is_null` and `not_null`. `in` takes a list and
the last two take no value. Values are compared exactly, so copy them from the table.

When a table has a column such as "individual or organization", use it in `companies_only`. When it
does not, use `not_null` on the business name column. Never use a column that holds a person's name
as `name_column`.

#### `industries`

- `words` are what people type. Give 1 to 5 everyday names. The first one is shown on each listing.
- `where` is column to value or list of values. Several columns must all fit. A list means any of
  them. `*` at the start means "contains", and `*` only at the end means "starts with". `*` at the start
  and `$` at the end mean "ends with", such as `* CO$`. `opendatasoft` and `data_fair` cannot do that.
- Leave `where` out when the whole list is that one trade.
- One code can appear once. Join several license types for one trade in a list.
- Leave out license types you are not sure about, and say so in `limits`.
- `mixed` is `true` when the publisher keeps different trades in one group, such as salons and banks
  under Services. Name them in `words`. A listing then shows them all, and the answer says to check.
- Split a group when another column settles the trade, such as the first digits of a license number.

#### `columns`

The listing fields are `website`, `phone`, `email`, `address.street`, `address.city`,
`address.region`, `address.postal_code`, `address.country`, `county`, `services`, `license.number`,
`license.type`, `license.status`, `license.issued`, `license.expires`, `parent`, `manager` and
`source_url`. Sizes are `size.NAME`, such as `size.employees` or `size.beds`. Name a size
by what its column says. If the column names no unit, currency or year, say so in `limits`. Do not call a
count of power units trucks. Anything else useful is
`facts.NAME`.

A column is text, a list that is joined with a space, or an object:

| Key | Does |
| --- | --- |
| `source` | List of source columns |
| `sep` | Text between joined columns. The default is a space |
| `first` | `true` takes the first filled column and joins nothing |
| `split` | Text between several values in one cell. Each one goes through `values`. With `"split": " "` the cell `RBC ROC` gives two services |
| `values` | Publisher code to words. Other values stay as they are |
| `date` | Format of a text date, such as `%m/%d/%Y`. It is shown as 2027-06-30. ISO dates need nothing. Any other date without a format is compared as text and loses current rows. The checker looks for it |
| `pattern` | Keeps group 1 of this expression. A ` | ` that `@lines` left inside the group becomes a blank |
| `blank` | Values that mean nothing is there |
| `case` | `title`, `upper` or `lower` |
| `pad` | Digits of a number that lost its first zeros, such as 5 for a ZIP code |
| `html` | `true` when the cells of a table hold HTML |
| `template` | Text around the value, such as `https://www.example.org/member/{}` |

A map file (KML or KMZ, such as one of Google My Maps) reads as a `table_file` too. Its columns are `name`,
`description`, `address`, `phoneNumber`, `folder` and the names of its own extra data. Lines in a cell are
joined with a bar.

In `json_list`, `NAME@lines` puts a bar between the lines of a text, so `"1 Main St\nDenver, CO"` is
`1 Main St | Denver, CO` for `pattern`. Tags in a cell are taken out before `pattern` is used. If the
expression holds `href`, they stay, so `href="/clubs/(\d+)"` finds the number in a link.

Two sources do not come from the publisher:

- `@rows` in a `table_file` with `repeats` is the number of rows of a company. With one row for each
  truck, `"size.trucks": "@rows"` counts the trucks. When the rows differ, `facts` and `services`
  list every value and the other fields show the first.
- `each.NAME` on a web page is our code for the part of the list a row is from, such as `each.region`
  for CO. It can also be a second key column.

A column with `pattern`, `values`, `split`, `date`, `pad`, `html` or `template`, or with several sources, cannot be filtered by the
publisher. `active_until` and `county` are the exceptions. Keep city, state and ZIP plain, or name
plain ones in `place_columns`.

Never map the name of a person, a home address or a personal phone. `manager` and `parent` are
companies. Emails are checked for you: only mailboxes such as info@ or the company's own name are
kept.

### Readers

| `reader` | `base` and `dataset` | Notes |
| --- | --- | --- |
| `socrata` | `https://HOST`, `abcd-1234` | Every filter goes to the publisher. A path such as `link.url` reads inside a link column |
| `ckan` | `https://HOST` before `/api/3/action`, resource ID | Uses SQL. Set `sql` to `false` when SQL is closed |
| `opendatasoft` | `https://HOST`, dataset ID | Gives at most 10,000 rows for one question. `active_until` needs a real date column |
| `data_fair` | `https://data.ademe.fr/data-fair/api/v1/datasets`, dataset ID | `*word*` in `where` finds small, large and first-letter capitals. Mixed capitals need their own value. `active_until` needs a real date column |
| `dkan` | The address before `/datastore/query`, dataset ID | A choice between values is checked here. Only tested with made-up replies |
| `arcgis` | The address up to `/FeatureServer` or `/MapServer`, number of the layer | For the map portals of states and cities. Dates need a real date column. Read live from Las Vegas and Alaska. Some services refuse a question with several filters, and that shows as an error. More than about 120 values with `*` in one entry are refused too, so write whole codes in long lists |
| `table_file` | The address of a CSV, Excel or PDF file, none. Old `.xls` files and a ZIP with one table work too | The whole file is read and kept in memory for 15 minutes |
| `html_cards` | The list page | See below |
| `json_list` | A JSON address that the public page itself loads | See below |
| `schema_org` | A list page with JSON-LD marks | See below |
| `wild_apricot` | The member directory page | Use the preset of the same name |

### Files made on request

Some sites build a file from a form on a page and then show a link to it. That needs four keys:

```json
"base": "https://example.gov/Lookup/GenerateRoster.aspx",
"file_request": {
  "page_form": "form#aspnetForm",
  "form": {"ctl00$roster": "on", "ctl00$types": ["63", "64"], "ctl00$go": "Continue"},
  "find": "OpenFileDownloadWindow\\((\\d+)",
  "then": "https://example.gov/Lookup/FileDownload.aspx?Idnt={}&Type=Comma"
}
```

The page is read first. Its form is sent back with its own hidden fields, and `form` fills in the rest. A
list sends one name several times. `find` has one group and reads the reply page. `then` is the address of
the file, with `{}` for that group.

### PDF files

A table needs the names that are printed above it, from left to right:

```json
"pdf": {
  "columns": ["LICENSE NUMBER", "NAME", "CITY", "PHONE"],
  "starts": "LICENSE NUMBER",
  "starts_with": "^\\d+$",
  "wrap": "below",
  "skip": ["^Page \\d+"]
}
```

| Key | What it holds |
| --- | --- |
| `columns` | Every printed name, also of columns you do not use. Names over two lines are one name. Write `#2` after a name that is there twice. The names must be the ones in the file, or reading stops |
| Left edges | Write `{"NAME": 85.0, "CITY": 270.0}` in place of the list to give the left edge of each column in points. Without them the reader looks for drawn lines, then for white space |
| `titled` | `false` when no page prints names. Then the left edges are needed |
| `starts` | A column with one line in every row, such as a license number or ZIP code. The default is the first |
| `starts_with` | An expression that this column matches. It keeps footers out |
| `wrap` | Where the other lines of a cell stand, seen from the line of `starts`: `below`, `around` or `above`. Leave it out when each row has one line, or when lines are drawn between the rows |
| `skip` | Expressions for lines that are no rows |
| `beside` | `true` when the table is wider than the paper: the second half of the pages holds the right-hand columns of the first half. Name all columns from left to right. Left edges on the second half count from 2000 |
| `on_pages` | Also for cards. An expression for a line that every page of the list has, such as `NURSING HOMES`. Other pages are left out, so each section of one file can be a list of its own, and an advertisement does not stop the reader |

Repeated names and page numbers do no harm. `NAME@lines` is a source with ` | ` between the lines of a
cell, for an address that is printed in one column.

Some files print each company as a block of lines, often two side by side:

```json
"pdf": {
  "cards": [72, 317],
  "starts_with": "Type:",
  "fields": {
    "name": "^[^|]*\\| (.*?) \\| Phone",
    "phone": "Phone Number: ([^|]*?) \\|",
    "city": "\\| ([^|]*?), [A-Z]{2} \\d{5}$"
  }
}
```

`cards` holds the left edge of each column of blocks. `starts_with` fits the first line of every block. A
blank line ends it. Each expression in `fields` has one group and reads the lines of a block with ` | `
between them. The names in `fields` are the source columns.

More keys for cards:

- `gap` is the space that ends a card, in letter sizes. The default is 1.8. Give more when a card has a wide
  space inside.
- `after_gap` is `true` when the first line is a bare name, so that `starts_with` would fit other lines too.
  A card then starts only after a space larger than `gap`, or at the top of a column.
- `headings` names lines above a group, such as `{"county": {"lefts": [22, 223], "fits": "[A-Z][a-z ]+"}}`.
  `lefts` has the left edge of the heading for each column of cards. `fits` matches the whole line. A
  heading counts down the column, then in the next column and on the next page. Its name is a source.

The checker cannot see a cell in the wrong column. Look at the city, ZIP and phone of a few rows. If a
ZIP code stands in the city, give the left edges. Scanned files hold pictures and cannot be read.
Text that a page cuts off is left out. When different texts lie on top of each other, reading stops.

### Web pages

For `html_cards` a source is a CSS selector inside the card. Add `@href` for an attribute. `@href`
alone reads the card itself, and `@lines` puts ` | ` between the lines of an address. `@lines` alone
reads the whole card that way. `@above:h2` is the last `h2` before the card, for a page that prints the
state or the trade once over many companies. For `json_list` it is a path such as `title.raw` or `tags.*.name`. For
`schema_org` it is a path in the mark, such as `address.addressLocality`, and `@page` is the path of
the page.

| Key in `pages` | What it holds |
| --- | --- |
| `rows` | Selector of one card, or the path to the list in the JSON. Empty means the reply is the list. When the rows are plain arrays, as table scripts send them, the position is the column name: `"0"`, `"1"` |
| `frame` | Selector of the box around the cards. It must be there even when nothing fits. Without it the page counts as a block page. `html_cards` needs it. Take a box that only the list has. `body`, `main` or `h1` stand on a block page too, so with one of them an empty page must have ten links at least to count as empty |
| `flat` | `html_cards` only. `true` when there is no box around a company. `rows` is then the element a company starts with, such as `h3`, and the card goes on up to the next one |
| `html_in` | `html_cards` only. For a reply in JSON whose text holds the cards. The path to that text, such as `Html`. `total` is then a path in the JSON too |
| `row_divider` | `json_list` only. For rows that are one text each, such as `1;Example LLC;Denver`. The position of a cell is its column name: `"0"`, `"1"` |
| `script_after` | `json_list` only. For a page that sets a variable to the list. An expression for the text right before it, such as `MARKERS\\s*=\\s*`. The JSON may stand in quotes or in base64. In a page made with Next.js, whose data is pushed as quoted text, write the expression for the text without its escapes, such as `"clubs":` |
| `next` | `none`, `page`, `offset` or `link` |
| `param`, `first` | Query parameter of the page and the number of the first page. The defaults are `page` and 1 |
| `size`, `size_param` | Rows on a full page, and the parameter that asks for that many |
| `more` | Selector or path of the next page link. Needed for `link`. For `page` it also tells the end |
| `last` | Selector of the last page link. Only the checker uses it, to count the list |
| `total` | Selector, path or `header:NAME` of the site's own count. `text:` and an expression with one group finds it anywhere in the reply |
| `send` | `form` when the site takes its parameters as a posted form, `json` when it takes a posted JSON object |
| `page_form` | With `send` as `form` only. CSS selector of a form on the page at `base`. Its hidden fields are read first and posted with `params`, as ASP.NET pages want |
| `body` | With `send` as `json` only. The object to post, with lists and numbers as the site wants them. `params` and the page are put into it at the top |
| `script` | `json_list` only. Selector of the script in the page that holds the JSON |
| `params` | Parameters that are always sent |
| `each` | Lists to read one after another. Name to `"A-Z"`, a list of values, or our code to the site's value, such as `{"region": {"CO": "6"}}`. It fills `{region}` in `base` or in a value of `params`, or a parameter of that name |
| `filters` | The site's own filters: `city`, `region`, `postal_code`, `country`, `query`. A parameter name, or `{"param", "style", "loose"}`. `style` is `as_typed`, `code` (CO), `name` (Colorado), `slug` (new-york) or `lower`. `loose` is for a search box that also matches other text |
| `max_per_call` | Pages read in one call, 1 to 10. The default is 5 |
| `sitemap`, `company_page`, `types` | `schema_org` only. The site map, an expression for company addresses in it, and the mark types |

Use the site's own state, category or letter filter whenever it has one. With `each` named `region`
only the state in the question is read, and with `letter` the letter of the company name comes first.
A `where` on a web page fills `each` or a parameter: `"where": {"category": "12"}`.

Some sites print the trade of a company and have no filter for it. Set `trades_on_row` to `true` in
`pages`. Then `where` names sources of the row and is checked here, as in
`"where": {"tags.*.name": ["Roofing", "*Gutter*"]}`. Counts are exact when the whole list is one page.
Without it `where` is sent to the site, so it may only name a parameter or a name in `each`. An entry
that names a selector there does not load, because every company would get the trade that was asked for.

When a page of its own holds more about one company, add `item`:

```json
"item": {
  "url": "https://www.example.org/member/{key}",
  "columns": {"name": "h1", "phone": ".phone", "website": "a.site@href"}
}
```

`listings.get` then reads that page. `name` is required for `html_cards`. Facts that are only there
are not used by `listings.search`, and the reply says so.

For a `json_list` whose page of one company is a web page, add `"html": true` to `item`. Its columns are then
CSS selectors. That page is read plainly, also when the list itself is a posted form or object.

Without `item`, `listings.get` works for tables, files and web lists on one page. It reads the list
again and finds the row by its key.

### Presets

| Preset | `base` | What to add |
| --- | --- | --- |
| `geodirectory` | The `/wp-json/geodir/v2/...` address of the list | Nothing |
| `wild_apricot` | The page of the member directory, such as `https://NAME.wildapricot.org/directory` | Columns that the site does not mark by type, and `item` |
| `novi_ams` | `https://HOST/members/directory-customer-list` | `"pages": {"params": {"directoryID": "629"}}`. The number is in the source of the directory page. Phone, website and address come along |

A Wild Apricot page loads its whole member list in one reply. The preset takes the first text as the
name, and the first website, phone and email. That was proved on one site, so check the result. When
a site differs, name the place of a field: `c2.0.v` is the first field in the second column of the
page and `c3.1.v` the second field in the third. For trades use the category field in `where`. The
number in `item.url`, `https://NAME.wildapricot.org/Sys/PublicProfile/{key}/FORM`, is the `FormId` in
the source of the directory page. A field of a profile page is `#idContainer123 .fieldBody`. Never map
the contact person. Many Wild Apricot sites list individual members, and those are not for this
source.

There is no preset for GrowthZone, ChamberMaster and MemberClicks. On 2026-12-25 every GrowthZone
site that was tried sent a Cloudflare challenge, and the member search of MemberClicks answered 401.
Do not work around that.

### Check it

```sh
uv run python scripts/check_industry_directories.py FILE.json
uv run python scripts/check_industry_directories.py FILE.json --live
uv run python scripts/check_industry_directories.py ONE-ID --live --trades
uv run python scripts/check_industry_directories.py FILE.json --live --write
uv run pytest tests/providers/test_industry_directories.py -q
```

- Without `--live` nobody is contacted. A file outside the repository works too.
- `--live` reads one page and prints the count and the share of rows with a phone, website, street
  and email. It never prints a company. It fails when a fact in `always` is missing in more than a
  fifth of the rows. A source column that does not exist also fails.
- `--trades` counts each trade. A trade without rows fails, which finds a wrong value in `where`.
- `--write` saves `counted` and `counted_on`. An entry with a problem is not written.
- A fixed day or year in a filter fails. See "Dates that move".
- A row of a file that joins two companies fails. The signs are two phones, two postal codes, two license
  numbers or two company endings in one cell, and a row fails with two of these signs. This finds PDF
  tables whose lines ran together. Repair `pdf` then.
- After a 401, 403 or 429 the checker asks that site nothing more. Its other entries are named as not
  asked.
- `--places` asks again with the city, postal code, county and state of one row. The row must come back.
- `--to-end` reads a list without a count to its end and counts it. Large lists take minutes.
- An entry whose `limits` speak of bought data needs `"bought": true`.
- A mistake in another file is printed, and your file is checked all the same.
- `--proxy-dns` is for machines that reach the web only through a proxy. Without
  it the error is "Could not resolve upstream host".

Files keep two spaces of indentation and a line break at the end.

### Directories we know but do not read

`src/pergamon/data/industry_directory_catalog.json` is one list. Each line has:

| Field | What it holds |
| --- | --- |
| `name`, `publisher`, `url` | As the source writes them |
| `group` | Broad industry group, such as `construction` |
| `words` | Trade words that people type, 1 to 30 |
| `naics` | Codes, only when sure |
| `kind`, `country`, `regions` | As above |
| `has` | Facts the source is seen to hold, by short name |
| `size` | How many it lists, in the source's own words. Leave out when it does not say |
| `status` | `not_built`, `script_only`, `login`, `blocked` or `paid` |
| `why` | One short sentence on why Pergamon does not read it |
| `seen` | `opened` when someone read the page. `search_result` when only a search result was seen |

Do not list a directory here that has an entry of its own.

### Lists that other providers already serve

`src/pergamon/data/industry_directories/elsewhere.json` holds `id`, `name`, `industries` (code to
words), `kind`, `places` (`US`, `US-TX` or `WORLD`), `provider`, `capability`, `options`,
`must_have` and `has`. In `options`, `{state}`, `{city}`, `{postal_code}` and `{query}` are filled
from the question, and an option that stays empty is left out. `must_have` names what the operation
cannot run without. A test checks every line against the real operation.
