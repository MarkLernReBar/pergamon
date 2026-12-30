# Pergamon provider catalog

Generated from the live provider registry. Do not edit by hand. Browse the [data-category guide](categories.md) for examples and task coverage.

| Category | Providers | Operations | What it covers |
|---|---:|---:|---|
| [Business & contacts](#business-contacts) | 51 | 106 | Company directories, startup lists, legal-entity registries, listed contacts, nonprofit records and tax returns, and professional registrations. |
| [Licensing & compliance](#licensing-compliance) | 6 | 9 | Occupational and business licenses, franchise-tax account status and local permit registers. |
| [Finance & markets](#finance-markets) | 29 | 65 | Company filings and the words inside them, financial statements, banks, exchange rates, crypto, business counts by industry, macro statistics and consumer complaints. |
| [Government & law](#government-law) | 21 | 37 | Local governments and school districts, legislation, parliaments, courts, regulations, recalls, patents, elections and government publications. |
| [Procurement & spending](#procurement-spending) | 12 | 25 | Open bids, public contracts, tenders, awards, recipients, subcontractors, government spending and cloud products cleared for federal use. |
| [Jobs & careers](#jobs-careers) | 14 | 25 | Public job boards and employer vacancy pages. |
| [Research & academia](#research-academia) | 22 | 39 | Scholarly papers, preprints, citations, research profiles and repositories. |
| [Health & medicine](#health-medicine) | 16 | 42 | Clinical trials, healthcare providers, medical practices, hospitals and their owners, drug labels, recalls and global health statistics. |
| [Science & biotech](#science-biotech) | 9 | 17 | Biodiversity, proteins, molecules, structures, species and consumer product composition. |
| [Science & space](#science-space) | 3 | 6 | Space launches, missions, satellites and orbital positions. |
| [Environment & weather](#environment-weather) | 12 | 23 | Weather, forecasts, floods, storms, earthquakes, fires, elevation, water and environmental hazards. |
| [Maps & geospatial](#maps-geospatial) | 5 | 8 | Geocoding, boundaries, addresses, elevation and public GIS layers. |
| [Places & travel](#places-travel) | 11 | 20 | Transit, flights, aircraft, lodging, public housing listings and holidays. |
| [News & social](#news-social) | 11 | 23 | News coverage, RSS feeds, search trends, community discussions, blogs and social posts. |
| [Culture & arts](#culture-arts) | 10 | 19 | Museum artworks, music, television, historical advertising and image collections. |
| [Books & libraries](#books-libraries) | 5 | 9 | Library catalogues, digitised books, archives and bibliographic records. |
| [Sports & games](#sports-games) | 8 | 10 | Sports standings, game statistics, fantasy leagues, chess and game data. |
| [Technology & software](#technology-software) | 25 | 42 | Software packages, repositories, vulnerabilities, releases, models and AI services. |
| [Web & reference](#web-reference) | 10 | 17 | Encyclopaedias, structured knowledge, dictionaries, free and throwaway email domains, web rankings and pageviews. |
| [Data catalogs](#data-catalogs) | 1,595 | 3,403 | Open-data portals and catalog adapters for finding dataset metadata and, where supported, rows. |

## Business & contacts

Company directories, startup lists, legal-entity registries, listed contacts, nonprofit records and tax returns, and professional registrations.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **AllBiz Business Directory** (`allbiz`) | `businesses.search`, `profiles.get` | AllBiz public directory listings; verify current terms and treat listed contacts and firmographics as directory claims, not independently verified facts — AllBiz |
| **ARES Czech Business Register** (`ares-cz`) | `organizations.get` | Czech public register data; terms apply — ARES / Czech Ministry of Finance |
| **Better Business Bureau Directory** (`bbb`) | `businesses.search`, `profiles.get` | Better Business Bureau public directory listings; verify current terms and treat ratings, accreditation and listed contacts as directory claims — Better Business Bureau (BBB) |
| **BrasilAPI (Receita Federal CNPJ)** (`brasilapi`) | `companies.get` | Community aggregation of Receita Federal open data; BrasilAPI MIT — BrasilAPI / Receita Federal do Brasil |
| **Brønnøysund Register Centre (Norway)** (`brreg-enhetsregisteret`) | `companies.search`, `companies.get` | Norwegian Licence for Open Government Data (NLOD) — Brønnøysund Register Centre (Brønnøysundregistrene) |
| **Canadian Numbering Administrator** (`cnac`) | `prefixes.get` | CNA numbering reports. Check terms before reuse. — Canadian Numbering Administrator |
| **Company website reader** (`company-site`) | `site.software`, `claims.read`, `software.signatures` | Each website belongs to its company and keeps its own terms. Quote briefly and link the page. — The company's own public website |
| **Connecticut Business Registry** (`connecticut-registry`) | `businesses.search`, `businesses.get`, `principals.search`, `liens.search` | Public domain — Connecticut Secretary of the State |
| **Consolidated Screening List** (`consolidated-screening-list`) | `entities.search` | U.S. Government public data; screening hits require review before any action — U.S. Department of Commerce, International Trade Administration |
| **Custom Local Lakehouse Tables (DuckDB)** (`lakehouse-table`) | `tables.list`, `rows.query` | User-imported public open datasets. — Local registered public dataset table |
| **DOL Form 5500 Benefit Plans (Local Lakehouse)** (`dol-form5500`) | `plans.search` | U.S. Government public-domain data (DOL EBSA). — U.S. Department of Labor — EBSA Form 5500 |
| **FAA Aircraft Register** (`faa-aircraft`) | `owners.search`, `aircraft.search` | U.S. Government public domain — Federal Aviation Administration (FAA) |
| **FAA Charter Operators** (`faa-charter-operators`) | `operators.search` | U.S. Government public domain — Federal Aviation Administration (FAA) |
| **findthatcharity.uk (UK charities)** (`uk-findthatcharity`) | `organizations.get`, `organizations.search` | Charity Commission register data under the Open Government Licence; aggregation CC0 — findthatcharity.uk / The Charity Commission for England and Wales |
| **FINRA BrokerCheck (United States)** (`finra-brokercheck`) | `companies.search` | Public regulatory disclosure data; FINRA terms apply — FINRA BrokerCheck |
| **First-Party Webpage Sizing & Schema.org Extractor** (`page-extract`) | `metrics.extract` | Publicly published webpage metadata and text. — Target public webpage |
| **FMCSA Fleet Register** (`fmcsa-fleets`) | `carriers.search`, `carriers.authority` | U.S. Government public data; fleet counts are reported by each company — Federal Motor Carrier Safety Administration (FMCSA) |
| **FMCSA SAFER Carrier Snapshot** (`fmcsa-safer`) | `carriers.get` | U.S. Government public data; verify authority and insurance on FMCSA before relying on it — Federal Motor Carrier Safety Administration (FMCSA) |
| **Form 5500 benefit brokers, insurers and plan vendors** (`form5500-services`) | `plans.vendors`, `vendors.clients`, `renewals.search` | U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/ — U.S. Department of Labor, Form 5500 datasets |
| **Foursquare Open Source Places (Parquet Lakehouse)** (`foursquare-places`) | `places.search` | Apache-2.0 — Foursquare Open Source Places |
| **French Company Notices (BODACC)** (`france-bodacc`) | `notices.search`, `companies.get` | Licence Ouverte 2.0 (etalab-2.0) — Direction de l'information légale et administrative (DILA), BODACC |
| **Funding and acquisition announcements** (`private-deals`) | `announcements.search`, `clearances.search` | Announcements belong to the companies that wrote them. FTC data is public. — PR Newswire and the US Federal Trade Commission |
| **GLEIF Legal Entities** (`gleif`) | `lei-records.search`, `lei-records.get`, `lei-records.parents` | GLEIF terms; LEI data is public — Global Legal Entity Identifier Foundation |
| **Hotel operators by contact email** (`hotel-operators`) | `operators.search`, `operators.hotels`, `hotels.search`, `hotels.planned`, `chains.coverage` | CC0-1.0, https://creativecommons.org/publicdomain/zero/1.0/ — All the Places |
| **Industry directories** (`industry-directories`) | `directories.find`, `listings.search`, `listings.get` | See the license of each directory — The publisher of each directory |
| **IP-to-Company Resolution (RIPEstat + PeeringDB)** (`ip-company`) | `ip.lookup` | Public RIPEstat and PeeringDB routing/registry metadata. — RIPE NCC RIPEstat & PeeringDB |
| **IRS tax preparers** (`irs-tax-preparers`) | `preparers.search`, `firms.search`, `areas.rank` | The IRS page states no license and no condition of use. It says the information 'is provided by the Internal Revenue Service under the Freedom of Information Act'. For holders who get unwanted email solicitations, the IRS points to Federal Trade Commission guidance on the CAN-SPAM Act of 2003. — Internal Revenue Service, PTIN information under the FOIA |
| **Nonprofit tax returns (Form 990)** (`nonprofit-filings`) | `filings.search`, `officers.list`, `contractors.list`, `grants.list`, `grants.search`, `affiliates.list`, `facilities.list`, `organizations.get`, `organizations.search` | Public IRS records. No separate license for GivingTuesday's copy was confirmed. — Internal Revenue Service, copy published by GivingTuesday |
| **Open Brewery DB** (`openbrewerydb`) | `breweries.search`, `breweries.get` | Open Brewery DB terms; verify redistribution rights — Open Brewery DB |
| **OpenCharities** (`opencharities`) | `organizations.search`, `organizations.get` | Check the relevant regulator's terms before republishing register data. — OpenCharities. Registers of the Charity Commission for England and Wales, the Scottish Charity Regulator and the Charity Commission for Northern Ireland. |
| **OpenStreetMap Asset & Capacity Sizing (Overpass)** (`osm-overpass`) | `places.sizing` | Open Database License (ODbL) 1.0. — OpenStreetMap contributors via Overpass API |
| **OSHA inspections and fines** (`osha-violations`) | `inspections.search`, `inspections.get` | US government work — US Department of Labor, Occupational Safety and Health Administration |
| **OSHA ITA Establishment Headcounts (Local Lakehouse)** (`osha-ita`) | `establishments.search` | U.S. Government public-domain data (OSHA). — U.S. Occupational Safety and Health Administration (ITA) |
| **Overture Maps Places (Parquet Lakehouse)** (`overture-places`) | `places.search` | CDLA-Permissive-2.0 / ODbL (see Overture Maps attribution). — Overture Maps Foundation (AWS Registry of Open Data) |
| **PRH YTJ Open Data (Finland)** (`finland-prh`) | `companies.search` | CC BY 4.0 (PRH open data) — Finnish Patent and Registration Centre (PRH), YTJ open data |
| **ProPublica Nonprofit Explorer** (`propublica-nonprofits`) | `organizations.search`, `organizations.get` | IRS Exempt Organizations public files (U.S. public data) served under ProPublica Nonprofit Explorer API terms — ProPublica Nonprofit Explorer |
| **Recherche d'entreprises (France)** (`fr-recherche-entreprises`) | `companies.search`, `companies.get`, `companies.market` | Underlying INSEE SIRENE and INPI RNE data under Licence Ouverte 2.0 (Etalab); public API operated by DINUM — Annuaire des Entreprises (DINUM) |
| **Rental property managers** (`rental-managers`) | `managers.search`, `managers.properties`, `licences.search` | Oregon Affordable Housing Inventory: Oregon open data. The table states no licence and no guarantee against errors. New York City housing registrations: NYC Open Data Terms of Use. https://opendata.cityofnewyork.us/overview/#termsofuse Seattle Rental Property Registration: Public domain. Florida vacation rental licences: Florida public record. The state publishes the file for download and states no licence or guarantee. Florida apartment building licences: Florida public record. The state publishes the file for download and states no licence or guarantee. Nashville residential short-term rental permits: Nashville open data. The layer states no licence. Cleveland rental registrations: City of Cleveland open data. The layer states no licence. Los Angeles affordable housing projects: City of Los Angeles open data. The table states no licence. Chicago affordable rental housing developments: City of Chicago open data. https://www.chicago.gov/city/en/narr/foia/data_disclaimer.html HUD multifamily properties: U.S. Government public data. Minneapolis rental licences: City of Minneapolis open data. The layer states no licence. New Orleans short-term rental licences: City of New Orleans open data. The table states no licence. Bloomington rental permits: City of Bloomington open data. The table states no licence. Philadelphia rental licences: City of Philadelphia open data. https://www.phila.gov/terms-of-use/ Washington DC rental licences: DC Open Data. Creative Commons Attribution 4.0. Denver residential rental licences: City and County of Denver open data. Creative Commons Attribution 3.0. — Oregon Housing and Community Services; NYC Department of Housing Preservation and Development; Seattle Department of Construction and Inspections; Florida Department of Business and Professional Regulation; Florida Department of Business and Professional Regulation; Metropolitan Government of Nashville and Davidson County; City of Cleveland; Los Angeles Housing Department; City of Chicago; U.S. Department of Housing and Urban Development; City of Minneapolis; City of New Orleans; City of Bloomington, Indiana; City of Philadelphia, Department of Licenses and Inspections; District of Columbia Department of Licensing and Consumer Protection; City and County of Denver |
| **Research Organization Registry (ROR)** (`ror`) | `organizations.search`, `organizations.get` | CC0 1.0 — Research Organization Registry (ROR) |
| **SEC IAPD Investment Adviser Search** (`iapd`) | `firms.search`, `individuals.search` | U.S. Government public disclosure data; verify registration status and disclosures on IAPD — U.S. Securities and Exchange Commission (SEC) / FINRA IAPD |
| **State Company Registers (NY, OR, CO, TX, IA, PA)** (`state-company-registers`) | `companies.search`, `companies.get`, `principals.search`, `events.search` | Colorado marks its tables as public domain. New York and Oregon state no license on their main tables. Oregon marks its list of last month as a US government work. Texas, Iowa and Pennsylvania state none beside their lists. — New York State Department of State, Oregon Secretary of State Corporation Division, Colorado Department of State, Texas Comptroller of Public Accounts, Iowa Secretary of State, Pennsylvania Department of State, Connecticut Secretary of the State |
| **State layoff notices (WARN)** (`warn-notices`) | `layoffs.search`, `states.list` | Public records of each state. The state's own terms apply. — The labor or workforce agency of the state in each row |
| **UCC Liens in Colorado, Oregon, Connecticut and New York City** (`state-ucc-liens`) | `filings.search` | Public records of the Colorado, Oregon, and Connecticut Secretaries of State and the New York City Department of Finance. — Colorado Secretary of State; Oregon Secretary of State; Connecticut Secretary of the State; New York City Department of Finance, ACRIS |
| **UK large employers and UK importers and exporters** (`uk-company-lists`) | `employers.search`, `employers.get`, `traders.search`, `traders.get` | Open Government Licence v3.0 for both lists. The pay gap service applies it to all content and UK Trade Info to most of its content, unless stated otherwise. — Gender pay gap service, GOV.UK. © Crown copyright. HM Revenue and Customs, UK Trade Info. © Crown copyright |
| **US Coast Guard Vessels (USCG PSIX)** (`uscg-vessels`) | `vessels.search` | U.S. Government public domain (U.S. Coast Guard CGMIX / PSIX) — U.S. Coast Guard, Port State Information Exchange |
| **US Electric Power Plants (EIA)** (`us-power-plants`) | `plants.search` | U.S. Government public domain data (U.S. Energy Information Administration). — U.S. Energy Information Administration (EIA-860 / EIA-860M / EIA-923) |
| **US Electric Utilities** (`electric-utilities`) | `utilities.search` | U.S. Government public domain — U.S. Energy Information Administration, form EIA-861. Archived by Catalyst Cooperative (PUDL) on Zenodo |
| **US employer sizes from benefit plans and state registers** (`employer-registers`) | `headcounts.search`, `size_ranges.search`, `public_works.search` | Benefit plan filings are U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/. Oregon and New York publish their tables as open data and name no license. — U.S. Department of Labor, Form 5500 datasets. Oregon Department of Consumer and Business Services. New York State Department of Labor. |
| **VIES VAT validation (European Commission)** (`eu-vies`) | `companies.vat_check` | European Commission public service information — European Commission (VIES) |
| **Y Combinator company directory** (`yc-companies`) | `companies.search`, `companies.get` | No license is stated by the yc-oss/api repository. The records come from Y Combinator's public company directory. Check Y Combinator's terms before you republish them. — Y Combinator company directory, copied by yc-oss/api on GitHub |
| **Yellow Pages Business Directory** (`yellowpages`) | `businesses.search`, `profiles.get` | Yellow Pages public directory listings; verify current terms and treat listed details as directory claims, not independently verified facts — Yellow Pages |

## Licensing & compliance

Occupational and business licenses, franchise-tax account status and local permit registers.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Municipal business-license registers** (`business-licenses`) | `businesses.search`, `contractors.washington`, `contractors.permits`, `pest_control_licenses.search` | Dataset-specific portal terms of use; see source_urls per call — City and state open-data publishers |
| **State licensed asbestos contractors** (`asbestos-contractors`) | `contractors.search` | Public state licensing records. Each state sets its own terms. — California Department of Industrial Relations (Cal/OSHA); Delaware Division of Facilities Management; Florida Department of Business and Professional Regulation; Illinois Department of Public Health; Virginia Department of Professional and Occupational Regulation; Washington State Department of Labor and Industries |
| **Texas Comptroller Franchise Tax Account Status** (`texas-comptroller-franchise-tax`) | `account_status.search` | Texas public record; verify account status on the official page — Texas Comptroller of Public Accounts |
| **Texas TDLR Active Licenses** (`texas-tdlr-licenses`) | `licenses.search` | Texas public record; verify current status before relying on a row — Texas Department of Licensing and Regulation (TDLR) |
| **US Demolition Permits & Asbestos Notices** (`city-demolition-permits`) | `permits.search` | Public open data of each participating state, county and city agency. — Missouri DNR; Chicago CDPH/DOB; Cook County DES; Austin DSD; Seattle SDCI; NYC DOB NOW; New Orleans Safety & Permits; San Francisco DBI |
| **USDA inspected meat, poultry and egg plants** (`food-plant-inspections`) | `establishments.search` | U.S. Government public-domain open data (USDA FSIS & FDA openFDA). — USDA Food Safety and Inspection Service (FSIS) & U.S. FDA openFDA |

## Finance & markets

Company filings and the words inside them, financial statements, banks, exchange rates, crypto, business counts by industry, macro statistics and consumer complaints.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Census Business Counts** (`census-business-counts`) | `industries.search`, `establishments.count`, `establishments.top_areas`, `firms.by_size` | U.S. Government work, public domain in the United States — U.S. Census Bureau |
| **Census Business Dynamics** (`census-business-dynamics`) | `growth.rank`, `growth.trend`, `firms.profile` | U.S. Government work, public domain in the United States — U.S. Census Bureau, Business Dynamics Statistics |
| **CFPB Consumer Complaint Database** (`cfpb-complaints`) | `complaints.search`, `complaints.aggregate` | CC0 public domain (CFPB Consumer Complaint Database); no complaint narratives are returned — Consumer Financial Protection Bureau |
| **Coinbase Exchange** (`coinbase-exchange`) | `crypto.spot` | Coinbase Exchange public market data under Coinbase Exchange API terms — Coinbase Exchange |
| **CoinGecko** (`coingecko`) | `crypto.price` | CoinGecko free public API; attribution required — CoinGecko |
| **Coinpaprika** (`coinpaprika`) | `crypto.global` | Coinpaprika public API; attribution required — Coinpaprika |
| **DBnomics** (`dbnomics`) | `observations.get` | DBnomics aggregate under ODbL. BLS source terms apply. — Bureau of Labor Statistics via DBnomics |
| **DeFiLlama** (`defillama`) | `defi.chain` | DeFiLlama open API data — DefiLlama |
| **Eurostat** (`eurostat`) | `macro.dataset`, `unemployment.monthly`, `cost_of_living.index` | Eurostat statistics reusable under CC BY 4.0 — Eurostat / European Commission |
| **FDIC BankFind Suite** (`fdic-banks`) | `institutions.search`, `institutions.get`, `financials.get`, `locations.search`, `deposits.branches` | FDIC public data via the BankFind Suite API; no registration or key required — Federal Deposit Insurance Corporation (FDIC) |
| **Frankfurter exchange rates** (`frankfurter`) | `rates.range`, `rates.latest`, `currencies.list` | Frankfurter is open source (MIT); rates come from official central-bank sources published on frankfurter.dev/providers — Frankfurter (frankfurter.dev); ECB and other official sources |
| **HM Land Registry Price Paid Data** (`uk-land-registry`) | `house_prices.search` | Open Government Licence v3.0 (HM Land Registry) — HM Land Registry Price Paid Data |
| **Kraken** (`kraken`) | `crypto.ticker` | Kraken public market data under Kraken API terms — Kraken Exchange |
| **Languages spoken at home in US places (Census)** (`census-languages`) | `areas.search`, `states.languages` | US government work — U.S. Census Bureau, American Community Survey 5-year estimates |
| **NCUA Credit Unions** (`ncua-credit-unions`) | `institutions.search`, `institutions.get`, `branches.search`, `institutions.changes` | U.S. Government work. Each credit union reports its own facts. — National Credit Union Administration (NCUA) |
| **Open Prices** (`open-prices`) | `prices.search` | ODbL (Open Prices / Open Food Facts) — Open Prices contributors |
| **PCAOB Audit Firms and Partners** (`pcaob-form-ap`) | `audits.search`, `clients.search`, `changes.search`, `firms.rank` | PCAOB Terms of Use (https://pcaobus.org/privacypolicy). They allow 'the use, publication, display or distribution of all or any portion' of forms and similar public materials, with attribution and without changes. They also forbid, without written consent, to 'sell, resell or otherwise exploit for any commercial purposes, the use of or access to a Website', and to use 'automated tools or similar data gathering and extraction methods'. The AuditorSearch page offers this file under 'Download the entire data set'. Read the terms before you reuse the data. — Source: Public Company Accounting Oversight Board, www.pcaobus.org |
| **SBA small business loans** (`sba-loans`) | `loans.search`, `loans.rank`, `ppp_loans.search` | U.S. Government Works, https://www.usa.gov/publicdomain/label/1.0/ — U.S. Small Business Administration, 7(a) and 504 FOIA and PPP FOIA datasets on data.sba.gov |
| **SEC EDGAR** (`sec`) | `companies.get`, `companies.revenue`, `filings.search`, `companies.search`, `financials.concept`, `filings.history` | U.S. Government public records; SEC fair-access terms apply — U.S. Securities and Exchange Commission |
| **SEC EDGAR snapshot (independent)** (`edgar-snapshot`) | `issuers.search`, `filings.history`, `financials.concept` | U.S. Government public-domain data (SEC EDGAR bulk files) as re-hosted by syncster-data on Hugging Face; the dataset card declares license 'other' — Source: U.S. Securities and Exchange Commission (EDGAR bulk data), re-hosted unchanged except for conversion to Parquet by syncster-data/economic-data on Hugging Face. Not affiliated with or endorsed by the SEC or syncster-data. |
| **SEC Filing Text Search** (`sec-fulltext`) | `filings.search`, `events.search` | U.S. Government public-domain filings — U.S. Securities and Exchange Commission (EDGAR full-text search) |
| **SEC Form ADV Investment Advisers (IAPD Compilation)** (`sec-form-adv`) | `advisers.search`, `advisers.funds` | Public disclosure data of the SEC and the states (Form ADV). — U.S. Securities and Exchange Commission, Investment Adviser Public Disclosure |
| **SEC Form D Private Funding Filings** (`sec-form-d`) | `offerings.search` | U.S. Government public-domain SEC EDGAR filings. — U.S. Securities and Exchange Commission (EDGAR EFTS) |
| **SEC Public Company Revenue Screens** (`sec-revenue-screens`) | `companies.search` | U.S. Government public records; SEC fair-access terms apply — U.S. Securities and Exchange Commission (SEC EDGAR) |
| **State Bank Charters (WA, ND)** (`us-bank-charters`) | `institutions.search` | State regulator public directory. Check the regulator's licence and terms before redistribution. — Washington State Department of Financial Institutions; North Dakota Department of Financial Institutions |
| **U.S. Bureau of Labor Statistics** (`bls`) | `series.observations` | U.S. federal government public data, in the public domain; BLS asks for attribution of the Bureau of Labor Statistics as the source — U.S. Bureau of Labor Statistics |
| **U.S. Treasury Fiscal Data** (`treasury-fiscaldata`) | `debt_to_penny.series`, `avg_interest_rates.series`, `rates_of_exchange.series` | U.S. Department of the Treasury open data: free to copy, adapt, and redistribute for commercial or non-commercial use without restriction — Bureau of the Fiscal Service, U.S. Department of the Treasury |
| **UN Comtrade** (`comtrade`) | `trade.preview` | UN Comtrade data under UN terms; public preview limited — United Nations Comtrade |
| **World Bank Data** (`worldbank`) | `indicators.series`, `countries.list`, `indicators.list` | CC BY 4.0 for World Development Indicators unless noted — The World Bank |

## Government & law

Local governments and school districts, legislation, parliaments, courts, regulations, recalls, patents, elections and government publications.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **.gov Domain Registry** (`dotgov-domains`) | `domains.search` | CC0-1.0 — Cybersecurity and Infrastructure Security Agency (CISA), .gov registry |
| **Census Bureau List of Governments** (`census-government-units`) | `units.search` | U.S. Government work, public domain in the United States — U.S. Census Bureau |
| **CourtListener** (`courtlistener`) | `opinions.search` | CourtListener terms; court records are public — Free Law Project / CourtListener |
| **CPSC Recalls** (`cpsc`) | `recalls.search` | U.S. Government work in the public domain — U.S. Consumer Product Safety Commission |
| **Câmara dos Deputados (Brazil)** (`brazil-camara`) | `deputies.search` | Open data terms of the Câmara dos Deputados (Dados Abertos) — Câmara dos Deputados (Brazil) |
| **eCFR (Code of Federal Regulations)** (`ecfr`) | `titles.list`, `documents.search` | U.S. Government public data; eCFR terms apply — eCFR / U.S. National Archives and Records Administration |
| **EPO linked open data (EP patent publications)** (`epo-patents`) | `patents.get`, `patents.by_applicant` | CC BY 4.0, fair use policy. https://www.epo.org/en/searching-for-patents/data/linked-open-data — Contains data from the European Patent Office linked open EP data, licensed CC BY 4.0. Not an official EPO publication. |
| **European Parliament (MEPs)** (`eu-parliament`) | `meps.search` | CC BY 4.0 — © European Union (European Parliament open data portal) |
| **FEC PAC and Party Committee Totals** (`fec-committees`) | `totals.search` | U.S. Federal Election Commission public record. The FEC states that the names and addresses of individual contributors may not be sold or used for commercial purposes or to solicit contributions or donations (https://www.fec.gov/updates/sale-or-use-contributor-information/). This file holds committee-level summaries only and contains no contributor names or addresses. — Federal Election Commission, PAC and party summary file |
| **Federal Register** (`federalregister`) | `documents.search`, `documents.get`, `agencies.list` | U.S. Government public data; Federal Register terms apply — Office of the Federal Register / NARA |
| **Houses of the Oireachtas (Ireland)** (`ireland-oireachtas`) | `members.list`, `legislation.list`, `divisions.list` | CC BY 4.0 — Houses of the Oireachtas |
| **NHTSA Vehicle Safety** (`nhtsa`) | `vehicles.decode_vin`, `recalls.by_vehicle` | U.S. Government public domain data — National Highway Traffic Safety Administration (NHTSA) |
| **Open States** (`openstates`) | `bills.search` | Open States terms; source legislature terms vary — Open States |
| **openparliament.ca (Canada)** (`canada-openparliament`) | `politicians.list`, `votes.list` | Data from House of Commons of Canada records as republished by openparliament.ca — openparliament.ca, sourced from House of Commons of Canada records |
| **Regulations.gov** (`regulations`) | `documents.search` | U.S. Government public data; Regulations.gov terms apply — Regulations.gov |
| **Scottish Parliament (MSPs)** (`scotland-parliament`) | `members.search` | Scottish Parliamentary Corporate Body open data terms — Scottish Parliament (data.parliament.scot open data) |
| **UK Parliament Members** (`uk-parliament`) | `members.search`, `members.get` | Open Parliament Licence v3.0 — UK Parliament (members data service) |
| **US Lobbying Disclosures** (`us-lobbying`) | `clients.search`, `clients.get`, `firms.clients` | Public record. The LDA.gov API terms set no controls over end use. They ask users to give the date the data was retrieved and to state clearly that the “Senate Office of Public Records cannot vouch for the data or analyses derived from these data after the data have been retrieved from LDA.gov.” The content may not be modified and still be cited as LDA.gov, and the Senate seal may not be used. The API allows 15 requests a minute without a key. https://lda.gov/api/tos/ — U.S. Senate Office of Public Records and Clerk of the House, LDA.gov |
| **US Reports (Caselaw Access Project)** (`us-reports`) | `cases.search`, `cases.get` | Caselaw Access Project data and metadata are released by the President and Fellows of Harvard College under CC0 1.0 Universal (see https://case.law/terms/). The text is raw OCR provided as is, without warranty. — Caselaw Access Project, Harvard Law School Library Innovation Lab (https://case.law/). Harvard asks that the project be credited and that improvements stay freely available. |
| **US Schools and Colleges** (`us-schools`) | `districts.search`, `districts.get`, `schools.search`, `colleges.search` | ODC-By 1.0 (https://opendatacommons.org/licenses/by/1-0/) — US Department of Education Common Core of Data, US Department of Education Civil Rights Data Collection, US Department of Education Integrated Postsecondary Education Data System and US Census Bureau Small Area Income and Poverty Estimates, via Education Data Portal, Urban Institute, under ODC Attribution License |
| **Washington State Legislature bills** (`wa-bills`) | `bills.get`, `bills.history` | Washington State Legislature public information; see https://leg.wa.gov/pages/disclaimer.aspx for the publisher's terms and disclaimer — Washington State Legislature, Legislative Information (leg.wa.gov) |

## Procurement & spending

Open bids, public contracts, tenders, awards, recipients, subcontractors, government spending and cloud products cleared for federal use.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **FedRAMP Marketplace** (`fedramp-marketplace`) | `products.search`, `agencies.search`, `assessors.search`, `products.get` | U.S. Government public data. The repository states no license. Product descriptions are written by the vendors — FedRAMP Marketplace, U.S. General Services Administration (GSA) |
| **Find a Tender (UK)** (`uk-find-a-tender`) | `tenders.search`, `awards.search`, `notices.get` | Open Government Licence v3.0 — Contains public sector information licensed under the Open Government Licence v3.0. Source: Find a Tender, Cabinet Office. |
| **Grants.gov funding opportunities** (`grants-gov`) | `opportunities.search`, `opportunities.get` | Records of the U.S. government. This product uses the Grants.gov API but is not endorsed or certified by the U.S. Department of Health and Human Services. Check the terms on www.grants.gov before you republish the records. — Grants.gov, U.S. Department of Health and Human Services |
| **SAM.gov** (`sam-gov`) | `opportunities.search`, `contractors.search` | U.S. Government public data — U.S. General Services Administration (SAM.gov) |
| **SAM.gov Contract Opportunities** (`sam-opportunities`) | `notices.search`, `notices.get` | U.S. Government work — SAM.gov (U.S. General Services Administration) |
| **Seattle sold fleet equipment** (`fleet-sales`) | `equipment-sales.search` | Public Domain (City of Seattle open data, Socrata license id PUBLIC_DOMAIN) — City of Seattle |
| **Tenders Electronic Daily (TED)** (`ted`) | `notices.search` | TED notice data reuse permitted with attribution (EU Decision 2011/833/EU) — Tenders Electronic Daily, Publications Office of the European Union |
| **UK Contracts Finder** (`contracts-finder`) | `notices.search`, `notices.buyer_contacts` | UK public sector information; notice text under Open Government Licence — Contracts Finder (UK Cabinet Office) |
| **US Local & State Procurement Bids** (`public-procurement-bids`) | `bids.search` | Public open data of each participating state, county and city government. — NYC City Record Online; LA RAMP; State of Delaware; Montgomery County MD; City-Parish of Baton Rouge; Illinois CDB; City of Chicago |
| **USAspending** (`usaspending`) | `awards.search`, `awards.get` | U.S. Government public data; USAspending terms apply — USAspending.gov / U.S. Department of the Treasury |
| **USAspending recipients and subawards** (`usaspending-recipients`) | `recipients.search`, `recipients.get`, `subawards.search`, `recipients.top` | U.S. Government public data. DUNS numbers come from Dun & Bradstreet, which limits their commercial and marketing use — USAspending.gov / U.S. Department of the Treasury |
| **World Bank procurement notices** (`worldbank-procurement`) | `notices.search` | World Bank open data; attribution to the World Bank required — World Bank Group |

## Jobs & careers

Public job boards and employer vacancy pages.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Ashby job boards** (`ashby`) | `board.get` | Public job-board data; employer content terms apply — Ashby / hiring employer |
| **ATS Technographics, Org-Chart & Hiring Signals** (`ats-intel`) | `board.analyze` | Public employer job board postings. — Public employer ATS job board |
| **BambooHR job boards** (`bamboohr`) | `jobs.list`, `jobs.get` | Public job-board data; employer content terms apply — BambooHR / hiring employer |
| **Breezy HR job boards** (`breezy`) | `jobs.list` | Public job-board data; employer content terms apply — Breezy HR / hiring employer |
| **Employer careers pages** (`employer-pages`) | `jobs.list`, `jobs.from_url`, `hiring.notice` | Employer website terms. Link to the original posting. — Employer careers page |
| **Greenhouse job boards** (`greenhouse`) | `jobs.list`, `jobs.get` | Public job-board data; employer content terms apply — Greenhouse / hiring employer |
| **Job titles and occupations (O*NET database)** (`occupation-titles`) | `titles.match`, `occupations.get`, `technology.occupations` | Creative Commons Attribution 4.0 International License (CC BY 4.0). Credit the O*NET Database with its version number and the U.S. Department of Labor, Employment and Training Administration, link to the license and say where changes were made. License page: https://www.onetcenter.org/license_db.html — This page includes information from the O*NET 31.1 Database by the U.S. Department of Labor, Employment and Training Administration (USDOL/ETA). Used under the CC BY 4.0 license. O*NET® is a trademark of USDOL/ETA. Pergamon has modified all or some of this information. USDOL/ETA has not approved, endorsed, or tested these modifications. |
| **Jobicy remote jobs** (`jobicy`) | `jobs.search` | Jobicy API public feed; credit Jobicy with a direct link to the source — Jobicy |
| **Lever job boards** (`lever`) | `postings.list`, `postings.get` | Public job-board data; employer content terms apply — Lever / hiring employer |
| **Pinpoint job boards** (`pinpoint`) | `jobs.list`, `jobs.get` | Public job-board data; employer content terms apply — Pinpoint / hiring employer |
| **Remote OK jobs** (`remoteok`) | `jobs.search` | Remote OK API terms: link back to the posting and credit Remote OK as source — Remote OK |
| **SmartRecruiters** (`smartrecruiters`) | `postings.list`, `postings.get` | Public job-board data; employer content terms apply — SmartRecruiters / hiring employer |
| **Workable job boards** (`workable`) | `jobs.list`, `jobs.get` | Public job-board data; employer content terms apply — Workable / hiring employer |
| **Workday career sites** (`workday`) | `jobs.search`, `jobs.get` | Public job-board data; employer content terms apply — Workday / hiring employer |

## Research & academia

Scholarly papers, preprints, citations, research profiles and repositories.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **arXiv** (`arxiv`) | `papers.search`, `papers.get` | CC0 metadata; full-text licenses vary — arXiv |
| **bioRxiv / medRxiv** (`biorxiv`) | `preprints.list` | Preprint metadata; bioRxiv/medRxiv content under the authors' chosen licenses — Cold Spring Harbor Laboratory bioRxiv / medRxiv preprint servers |
| **Crossref** (`crossref`) | `works.search`, `articles.search`, `works.get`, `journals.get`, `works.updates`, `works.references`, `journals.works` | CC0 metadata; individual content licenses vary — Crossref |
| **DataCite** (`datacite`) | `dois.search`, `dois.get` | DataCite terms; DOI metadata is generally factual — DataCite |
| **DOAJ** (`doaj`) | `articles.search`, `articles.get` | Article metadata CC0 1.0; DOAJ site content CC BY-SA 4.0 — Directory of Open Access Journals |
| **DOE OSTI** (`osti`) | `records.search` | U.S. Government public domain metadata; OSTI terms apply — U.S. Department of Energy Office of Scientific and Technical Information |
| **Europe PMC** (`europepmc`) | `articles.search`, `articles.get` | Europe PMC terms; article licenses vary — Europe PMC / EMBL-EBI |
| **Figshare** (`figshare`) | `articles.search` | Figshare terms; item licenses vary — Figshare and item authors |
| **HAL Open Archive** (`hal`) | `publications.search`, `publications.get` | HAL metadata CC0 1.0; deposit full text keeps its own licence — HAL (CCSD) |
| **Harvard Dataverse** (`harvarddataverse`) | `datasets.search` | Dataverse terms; dataset licenses vary — Harvard Dataverse |
| **NASA NTRS** (`nasa-ntrs`) | `citations.search`, `citations.get` | NASA public domain; some records include third-party material — NASA Scientific and Technical Information Program |
| **NIH RePORTER** (`nih-reporter`) | `projects.search` | U.S. Government public domain metadata; NIH RePORTER terms apply — NIH Research Portfolio Online Reporting Tools (RePORTER) |
| **Nobel Prize Archive** (`nobelprize`) | `laureates.search`, `prizes.search` | Nobel Prize API terms — Nobel Prize Outreach |
| **Open Science Framework** (`osf`) | `projects.search` | OSF project metadata; individual projects under their own licenses — Center for Open Science - Open Science Framework |
| **OpenAIRE Graph** (`openaire`) | `research.search` | CC BY 4.0 / NC (OpenAIRE Graph metadata) — OpenAIRE Graph |
| **OpenAlex** (`openalex`) | `works.search`, `works.get` | CC0 1.0 metadata; linked full text keeps its own licence — OpenAlex (OurResearch) |
| **OpenCitations COCI** (`opencitations`) | `citations.list` | CC0 1.0 (OpenCitations data) — OpenCitations - OpenCitations COCI dataset |
| **OpenReview** (`openreview`) | `notes.search`, `venues.get` | OpenReview public API; each note carries its own licence — OpenReview |
| **ORCID** (`orcid`) | `people.get` | ORCID public data terms; record-level visibility applies — ORCID |
| **PLOS** (`plos`) | `articles.search` | Article metadata; PLOS content CC BY and similar open licenses — Public Library of Science (PLOS) |
| **PubMed and PMC** (`pubmed`) | `articles.search`, `articles.get` | NCBI data use policies; article licenses vary — U.S. National Library of Medicine |
| **Zenodo** (`zenodo`) | `records.search`, `records.get` | Record-specific licenses; Zenodo terms apply — Zenodo / CERN |

## Health & medicine

Clinical trials, healthcare providers, medical practices, hospitals and their owners, drug labels, recalls and global health statistics.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **340B drug discount program** (`hrsa-340b`) | `entities.search`, `entities.get` | US government work — Health Resources and Services Administration (HRSA) |
| **ClinicalTrials.gov** (`clinicaltrials`) | `studies.search`, `studies.get` | U.S. Government public registry; terms apply — ClinicalTrials.gov / U.S. National Library of Medicine |
| **CMS Care Compare** (`cms-care-compare`) | `hospitals.ratings`, `nursing-homes.search` | U.S. Government public domain — Centers for Medicare & Medicaid Services (CMS) |
| **CMS Facility, Clinician and Practice Size** (`cms-provider-metrics`) | `facilities.search`, `clinicians.search`, `practices.search`, `practice_clinicians.list`, `nursing_home_chains.search` | U.S. Government work (https://www.usa.gov/government-works) — Centers for Medicare & Medicaid Services (CMS) |
| **CMS Health Facility Ownership** (`cms-ownership`) | `owners.search`, `ownership_changes.search`, `facilities.search`, `service_parties.search` | U.S. Government work; ownership facts are reported by each facility — Centers for Medicare & Medicaid Services (CMS) |
| **CMS Hospital & Clinician Affiliations** (`cms-hospital-affiliations`) | `affiliations.search` | U.S. Government public domain (CMS Provider Data Catalog) — Centers for Medicare & Medicaid Services (CMS) |
| **CMS Hospital Provider Cost Report** (`cms-hospitals`) | `hospitals.search`, `access_agreements.search` | U.S. Government public data; data.cms.gov terms apply — Centers for Medicare & Medicaid Services (CMS), Hospital Cost Report |
| **CMS Open Payments** (`cms-open-payments`) | `payments.by_clinician` | U.S. Government public domain — Centers for Medicare & Medicaid Services (CMS) |
| **DailyMed** (`dailymed`) | `labels.search` | U.S. Government public data; DailyMed terms apply — DailyMed / U.S. National Library of Medicine |
| **FDA inspections** (`fda-inspections`) | `sites.search`, `inspections.search`, `citations.search` | US government work — US Food and Drug Administration (FDA) |
| **FDA Medical Device Makers and Clearances** (`fda-device-registrations`) | `establishments.search`, `products.search`, `listings.rank`, `clearances.search`, `approvals.search` | U.S. government data. openFDA gives its terms at https://open.fda.gov/terms/ and its license at https://open.fda.gov/license/. Pergamon could not open those pages when this was built, so read them before you republish. — U.S. Food and Drug Administration, openFDA |
| **Health record systems of US clinics and hospitals** (`health-record-systems`) | `organizations.search`, `hospitals.search`, `groups.search`, `clinicians.lookup` | Public use, as the publisher states. US government data — Office of the National Coordinator for Health Information Technology (ASTP/ONC) and Centers for Medicare & Medicaid Services |
| **NPI Registry** (`npi`) | `providers.search`, `providers.get` | U.S. Government public data; NPPES terms apply — Centers for Medicare & Medicaid Services |
| **openFDA** (`openfda`) | `drug.labels.search`, `recalls.search`, `drug.ndc.search`, `device.510k.search` | U.S. Government public data; openFDA terms apply — U.S. Food and Drug Administration / openFDA |
| **US community health centers (HRSA)** (`hrsa-health-centers`) | `organizations.search`, `sites.search`, `grants.search` | US government work — Health Resources and Services Administration (HRSA) |
| **WHO Global Health Observatory** (`who-gho`) | `indicators.list` | WHO data terms of use (aggregated public health statistics) — World Health Organization Global Health Observatory |

## Science & biotech

Biodiversity, proteins, molecules, structures, species and consumer product composition.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **AlphaFold Protein Structure Database** (`alphafold`) | `predictions.get` | CC BY 4.0 — AlphaFold DB / EMBL-EBI and Google DeepMind |
| **ChEMBL** (`chembl`) | `molecules.search`, `molecules.get` | CC BY-SA 3.0 — ChEMBL / EMBL-EBI |
| **GBIF** (`gbif`) | `species.search`, `species.get`, `occurrences.search`, `occurrences.get` | GBIF terms; dataset licenses vary — Global Biodiversity Information Facility |
| **iNaturalist** (`inaturalist`) | `taxa.search`, `observations.search` | iNaturalist terms; observation and media licenses vary — iNaturalist |
| **Open Beauty Facts** (`openbeautyfacts`) | `products.get` | ODbL (Open Beauty Facts) — Open Beauty Facts contributors |
| **Open Food Facts** (`openfoodfacts`) | `products.get`, `products.search` | Open Database License (ODbL); product images and data have separate rights — Open Food Facts contributors |
| **PubChem** (`pubchem`) | `compounds.search`, `compounds.get` | NCBI data use policies; source annotations vary — PubChem / U.S. National Library of Medicine |
| **RCSB Protein Data Bank** (`rcsb-pdb`) | `entries.get` | CC0 public domain structure data — RCSB Protein Data Bank |
| **UniProt** (`uniprot`) | `proteins.search`, `proteins.get` | CC BY 4.0 — UniProt Consortium |

## Science & space

Space launches, missions, satellites and orbital positions.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Launch Library 2** (`launchlibrary`) | `launches.upcoming`, `events.upcoming` | The Space Devs API terms — The Space Devs |
| **Spaceflight News API** (`spaceflightnews`) | `articles.search`, `blogs.search` | Spaceflight News API terms; article rights remain with publishers — The Space Devs |
| **Where the ISS at?** (`wheretheiss`) | `satellites.get`, `positions.list` | Where the ISS at? API terms — wheretheiss.at |

## Environment & weather

Weather, forecasts, floods, storms, earthquakes, fires, elevation, water and environmental hazards.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **EPA Facilities and Toxics Release Inventory** (`epa-plants`) | `plants.search`, `plants.chemicals`, `facilities.search` | U.S. Government public domain — U.S. Environmental Protection Agency (Envirofacts) |
| **EPA plants, violations and contacts** (`epa-facilities`) | `facilities.search`, `facilities.get`, `contacts.search`, `water_systems.search`, `greenchill_stores.search` | U.S. government work in the public domain — U.S. Environmental Protection Agency, ECHO and Envirofacts |
| **FEMA National Flood Hazard Layer** (`fema-nfhl`) | `flood_zones.lookup` | FEMA public data; verify the effective FIRM panel before relying on a flood determination — Federal Emergency Management Agency (FEMA), National Flood Hazard Layer |
| **NASA EONET** (`eonet`) | `events.list`, `categories.list` | NASA Earth Observatory public data; NASA data are not copyrighted — NASA Earth Observatory Natural Event Tracker |
| **National Park Service** (`nps`) | `parks.search`, `alerts.list` | U.S. Government public data; NPS API terms apply — National Park Service |
| **National Weather Service** (`nws`) | `alerts.active` | U.S. Government public data; NWS terms apply — NOAA / National Weather Service |
| **NOAA CO-OPS** (`noaa-coops`) | `stations.list`, `water_level.observations` | U.S. Government public domain data; NOAA CO-OPS terms apply — NOAA Center for Operational Oceanographic Products and Services |
| **NOAA Storm Events Database** (`noaa-storm-events`) | `events.search` | U.S. Government public data; event reports are preliminary and revisable — NOAA National Centers for Environmental Information (NCEI), Storm Events Database |
| **Open-Meteo** (`openmeteo`) | `forecast.get`, `geocoding.search` | Open-Meteo terms; underlying weather data licenses vary — Open-Meteo |
| **OpenFEMA** (`openfema`) | `declarations.search` | U.S. Government public data; OpenFEMA terms apply — Federal Emergency Management Agency (FEMA) |
| **USGS Earthquake Catalog** (`usgs`) | `earthquakes.search` | U.S. Government public data; USGS terms apply — U.S. Geological Survey |
| **USGS Water Data** (`usgs-water`) | `sites.nearby`, `readings.latest` | U.S. Government public domain data; USGS terms apply — U.S. Geological Survey |

## Maps & geospatial

Geocoding, boundaries, addresses, elevation and public GIS layers.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **ArcGIS public GIS layers** (`arcgis`) | `layers.query`, `catalog.search` | Dataset-specific licenses; ArcGIS terms apply — ArcGIS publisher |
| **Open Topo Data** (`opentopodata`) | `elevation.get` | Open Topo Data terms; DEM dataset licenses vary — Open Topo Data |
| **Photon (OpenStreetMap)** (`photon`) | `places.search`, `places.reverse` | OpenStreetMap ODbL data; Photon public API fair-use terms — OpenStreetMap contributors / komoot Photon |
| **U.S. Census TIGERweb boundaries** (`census-boundaries`) | `boundaries.get` | U.S. Census Bureau data (U.S. federal government work); see Census Bureau website policies and terms of service — Source: U.S. Census Bureau, TIGERweb |
| **Zippopotam.us** (`zippopotam`) | `postal.lookup`, `city.postal_codes` | Postal data adapted from GeoNames (CC BY 4.0); Zippopotam.us free API — Zippopotam.us / GeoNames |

## Places & travel

Transit, flights, aircraft, lodging, public housing listings and holidays.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **adsb.lol** (`adsb-lol`) | `aircraft.nearby` | adsb.lol open data terms (community ADS-B feeders) — adsb.lol community ADS-B feeders |
| **All the Places store locations** (`all-the-places`) | `brands.search`, `locations.search`, `brands.counts`, `brands.changes` | CC0-1.0, https://creativecommons.org/publicdomain/zero/1.0/ — All the Places. Categories from the Name Suggestion Index, BSD-3-Clause. Map counts from OpenStreetMap contributors. |
| **Census Geocoder** (`census-geocoder`) | `addresses.match`, `coordinates.lookup` | U.S. Government work. The Census Bureau states that you are free to reproduce census materials and asks to be cited as the source. No warranty. — Source: U.S. Census Bureau, Census Geocoder |
| **CityBikes** (`citybikes`) | `networks.search` | CityBikes API terms (free, attribution required) — CityBikes (api.citybik.es) and individual bike-share operators |
| **MBTA** (`mbta`) | `vehicles.by_route` | Massachusetts Bay Transportation Authority open data; free keyless API tier — Massachusetts Bay Transportation Authority |
| **Nager.Date Public Holidays** (`nagerdate`) | `holidays.list`, `countries.list` | Nager.Date API terms — Nager.Date |
| **NOAA Aviation Weather** (`aviationweather`) | `metar.current` | U.S. Government public domain data — NOAA Aviation Weather Center |
| **Official public home listings** (`listed-homes`) | `reo.search`, `housing-lotteries.search` | HUD open data (no warranty; see HUD terms) and NYC Open Data Terms of Use. Check each before reuse. — U.S. Department of Housing and Urban Development; NYC Department of Housing Preservation and Development |
| **South Tyrol Open Data Hub Stays** (`odh-stays`) | `accommodations.search`, `accommodations.detail`, `operating_seasons.search` | Per record: CC0 for LTS South Tyrol records; discoverswiss records are CC BY or CC BY-SA — Open Data Hub South Tyrol (NOI Techpark), data from LTS and other tourism sources |
| **Swiss Transport OpenData** (`swiss-transport`) | `locations.search` | Swiss transport open data; free keyless API tier — transport.opendata.ch (Swiss Transport Data) |
| **Transport for London** (`tfl`) | `lines.status`, `bikepoints.search` | Transport for London open data; free keyless access subject to TfL API terms — Transport for London |

## News & social

News coverage, RSS feeds, search trends, community discussions, blogs and social posts.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Bluesky public profiles** (`bluesky`) | `profiles.search`, `profiles.get` | Public profile data; Bluesky Terms of Service apply (https://bsky.social/about/support/tos) — Bluesky public AppView API (public.api.bsky.app) |
| **DEV Community** (`devto`) | `articles.search`, `articles.get` | DEV Community terms; author content licenses vary — DEV Community / Forem |
| **GDELT 2.0 Doc API** (`gdelt`) | `news.search`, `news.volume` | GDELT data provided for research use; GDELT Project terms apply — The GDELT Project |
| **Google Trends trending searches (RSS)** (`google-trends-rss`) | `searches.trending` | Google Trends data from the public RSS export that Google documents at https://support.google.com/trends/answer/3076011. Use is governed by the Google Terms of Service (https://policies.google.com/terms). Google does not guarantee that the data may be redistributed. — Source: Google Trends, trends.google.com. Terms: https://policies.google.com/terms |
| **Hacker News** (`hackernews`) | `feed.list`, `items.get`, `users.get`, `search` | Public API access; content rights remain with authors — Hacker News / Y Combinator |
| **Lemmy (lemmy.world)** (`lemmy`) | `posts.search` | Community content per forum rules; Lemmy is AGPLv3 — lemmy.world public API |
| **Lobsters** (`lobsters`) | `stories.list` | Story content rights remain with authors; Lobsters site terms apply — Lobsters JSON feed |
| **Mastodon (mastodon.social)** (`mastodon`) | `trends.tags` | Content rights remain with authors; Mastodon public API terms apply — mastodon.social public API |
| **Public newsroom headlines** (`public-news`) | `news.search` | Publisher copyright; headlines, short summaries and links only; no article redistribution — Each item is attributed to its publishing newsroom |
| **RSS and Atom feeds** (`feeds`) | `feeds.list`, `feed.read`, `pypi.releases` | Feed content terms apply — Feed publisher |
| **WordPress sites** (`wordpress`) | `posts.search`, `posts.get`, `pages.get`, `pages.search`, `terms.list` | Site content terms apply; adapter is open source — WordPress site authors |

## Culture & arts

Museum artworks, music, television, historical advertising and image collections.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **AdViews television commercials** (`adviews`) | `commercials.search`, `commercials.get` | Catalog metadata published by Internet Archive for the Duke University Libraries AdViews collection. The commercials are third-party advertising and rights vary, so this provider links to them and does not copy them. — AdViews, D'Arcy Masius Benton & Bowles Archives, Hartman Center, Duke University Libraries, via Internet Archive |
| **Art Institute of Chicago** (`artic`) | `artworks.search`, `artworks.get` | CC0 1.0 for collection data; artwork descriptions CC BY 4.0 — Art Institute of Chicago |
| **Cleveland Museum of Art** (`clevelandart`) | `artworks.search`, `artworks.get` | CC0 1.0 dataset; per-record share_license_status marks image rights — Cleveland Museum of Art |
| **Deezer** (`deezer`) | `tracks.search` | Deezer Public API, free for non-commercial use under Deezer developer terms — Deezer |
| **iTunes Search** (`itunes`) | `media.search`, `apps.search`, `apps.get`, `podcasts.episodes` | Apple iTunes Search API under Apple Media Services terms; content (c) Apple — Apple iTunes Search |
| **MusicBrainz** (`musicbrainz`) | `artists.search`, `releases.search`, `releases.get` | MusicBrainz core data CC0; API fair-use requires an identifying User-Agent — MusicBrainz (musicbrainz.org) |
| **NASA Image and Video Library** (`nasaimages`) | `media.search` | NASA media usage guidelines; third-party content may differ — NASA |
| **Openverse** (`openverse`) | `audio.search`, `images.search` | Per-item CC licenses; Openverse API terms — Openverse / WordPress Foundation |
| **radio-browser.info** (`radio-browser`) | `stations.search` | Community data under CC BY 4.0 per radio-browser.info — radio-browser.info community |
| **TVMaze** (`tvmaze`) | `shows.search` | TVMaze API free for non-commercial use; data (c) TVMaze and contributors — TVMaze (tvmaze.com) |

## Books & libraries

Library catalogues, digitised books, archives and bibliographic records.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **DigitalNZ** (`digitalnz`) | `records.search` | DigitalNZ metadata and item licences vary; check each record — DigitalNZ / National Library of New Zealand |
| **Gutendex (Project Gutenberg)** (`gutendex`) | `books.search` | Project Gutenberg public-domain terms; verify per-book rights — Project Gutenberg / Gutendex |
| **Internet Archive** (`internetarchive`) | `items.search`, `items.get`, `captures.search` | Internet Archive item metadata; Internet Archive asserts no new rights, per-item licenses and access status vary — Internet Archive |
| **Library of Congress** (`loc`) | `items.search`, `items.get` | Library of Congress metadata; most loc.gov content is a U.S. Government work in the public domain, individual items may carry third-party rights — Library of Congress |
| **Open Library** (`openlibrary`) | `books.search`, `works.get` | Internet Archive Open Library metadata; Internet Archive asserts no new rights, per-edition availability and rights vary — Open Library (Internet Archive) |

## Sports & games

Sports standings, game statistics, fantasy leagues, chess and game data.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Chess.com** (`chess`) | `players.get` | Chess.com Published-Data API terms; public profile data — Chess.com |
| **Jolpica F1 (Ergast)** (`jolpica-f1`) | `drivers.standings` | Ergast-compatible data as published by Jolpica; FIA timing data (c) Formula One — Jolpica F1 / ergast |
| **MLB Stats API** (`mlb-stats`) | `teams.search` | Unofficial public MLB Stats API; MLB data (c) Major League Baseball — MLB Stats API / Major League Baseball |
| **NHL Stats API** (`nhl`) | `teams.search` | Unofficial public NHL API; data (c) National Hockey League — NHL Stats API / National Hockey League |
| **OpenLigaDB** (`openliga`) | `matches.matchday` | OpenLigaDB open data API (openligadb.de) — OpenLigaDB |
| **PokéAPI** (`pokeapi`) | `pokemon.get`, `types.get` | PokéAPI terms; sprites and game content have separate rights — PokéAPI |
| **Sleeper fantasy football** (`sleeper`) | `leagues.scoring_settings`, `leagues.weekly_matchups` | Sleeper API terms: free for non-commercial use; contact Sleeper to license commercial use — Sleeper (docs.sleeper.com); free for non-commercial use |
| **Steam public reviews** (`steam-reviews`) | `reviews.app` | Public Steam review data; Steam Web API Terms of Use apply (https://steamcommunity.com/dev/apiterms) — Valve Steam Web API (IUserReviewsService/GetAppReviews) |

## Technology & software

Software packages, repositories, vulnerabilities, releases, models and AI services.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Certificate Transparency Logs (crt.sh)** (`ct-logs`) | `subdomains.search` | Public Certificate Transparency log data via Sectigo crt.sh. — crt.sh / Certificate Transparency Logs |
| **CISA Known Exploited Vulnerabilities** (`cisa`) | `kev.list` | U.S. Government public data; CISA terms apply — Cybersecurity and Infrastructure Security Agency |
| **crates.io** (`crates`) | `crates.search`, `crates.get` | crates.io terms; crate licenses vary — crates.io |
| **Disposable Email Domains** (`disposable-domains`) | `domains.check` | CC0 — Disposable Email Domains contributors |
| **DNS Technographics (DoH)** (`dns-tech`) | `records.inspect` | Public DNS protocol data via Cloudflare 1.1.1.1 DoH. — Public DNS records queried via Cloudflare DoH |
| **Docker Hub** (`dockerhub`) | `repositories.search`, `tags.list` | Docker Hub terms; image licenses vary — Docker Hub |
| **endoflife.date** (`endoflife`) | `products.get` | endoflife.date data and API terms — endoflife.date |
| **FIRST EPSS** (`firstepss`) | `scores.get` | FIRST EPSS terms — FIRST.org |
| **GDPR Subprocessor & Trust Center Parser** (`trust-center`) | `subprocessors.inspect` | Publicly published GDPR compliance disclosures. — Target company public subprocessor disclosure |
| **GitHub** (`github`) | `repos.get`, `users.get`, `releases.latest` | GitHub terms; repository licenses vary — GitHub |
| **Hugging Face Hub** (`huggingface`) | `models.search`, `datasets.search`, `spaces.search` | Hub terms apply. Check the repository license and gating before reuse. — Hugging Face Hub and repository authors |
| **Maven Central** (`maven`) | `artifacts.search` | Maven Central terms; artifact licenses vary — Maven Central / Sonatype |
| **npm** (`npmjs`) | `packages.get`, `packages.search` | npm terms; package licenses vary — npm |
| **NuGet** (`nuget`) | `packages.search` | NuGet terms; package licenses vary — NuGet |
| **NVD CVE API** (`nvd`) | `vulnerabilities.search` | U.S. Government public data; NVD terms apply — National Institute of Standards and Technology (NIST) |
| **OpenRouter model catalog** (`openrouter`) | `models.list` | Model metadata via OpenRouter public API — OpenRouter |
| **OSV.dev** (`osv`) | `vulnerabilities.get`, `vulnerabilities.query` | OSV.dev data and API terms — OSV.dev |
| **Packagist** (`packagist`) | `packages.search` | Packagist terms; package licenses vary — Packagist |
| **PyPI** (`pypi`) | `packages.get`, `releases.get` | PyPI terms; package licenses vary — Python Package Index |
| **RubyGems** (`rubygems`) | `gems.search` | RubyGems terms; gem licenses vary — RubyGems |
| **Stack Exchange** (`stackexchange`) | `questions.search` | CC BY-SA; Stack Exchange API terms — Stack Exchange contributors |
| **Systems mentioned in job ads** (`job-ad-tools`) | `tools.mentioned`, `boards.find`, `employers.search`, `tools.list` | Public job-board data. The ads belong to the employer and its content terms apply. — The hiring employer, through its public job board |
| **Version-specific official documentation** (`version-docs`) | `readthedocs.resolve`, `readthedocs.versions`, `python.resolve` | Documentation URLs and build metadata; each docs site keeps its own licence — Read the Docs; Python Software Foundation (docs.python.org) |
| **Web Stack Fingerprinting** (`web-tech`) | `stack.detect` | Public HTTP response metadata from target website. — Target website public HTTP response |
| **WordPress plugin directory** (`wordpress-plugins`) | `plugins.search`, `plugins.get`, `makers.search`, `makers.get` | No terms of use or license for the data were found. api.wordpress.org/robots.txt says 'User-agent: * Disallow: /'. The API answers a bare call with a link to its public 'API Docs'. Listing text belongs to each plugin maker. Keep requests few. — WordPress.org plugin and theme directories, and the plugin makers |

## Web & reference

Encyclopaedias, structured knowledge, dictionaries, free and throwaway email domains, web rankings and pageviews.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **Chrome website popularity** (`crux-popularity`) | `sites.rank`, `sites.compare_months` | CC BY 4.0 for the Chrome UX Report data by Google. The zakird/crux-top-lists copy states no license of its own. — Chrome UX Report by Google, copied by zakird/crux-top-lists |
| **Datamuse** (`datamuse`) | `words.meanings`, `words.rhymes`, `words.suggestions` | Datamuse API terms — Datamuse |
| **Domain Registration Records** (`domain-registration`) | `domains.get` | Service subject to the registry's Terms of Use: https://www.verisign.com/domain-names/registration-data-access-protocol/terms-service/index.xhtml — Verisign, the registry for .com and .net |
| **Email domain lists** (`email-domain-lists`) | `domains.classify` | Public Suffix List MPL-2.0, Mail service catalog MIT, Site host catalog MIT, Disposable email domains blocklist CC0-1.0, FakeFilter BSD-3-Clause, University domains MIT, Free and disposable email domains MIT, Collected disposable email domains MIT — Mozilla Public Suffix List, disposable (GitHub), disposable-email-domains, FakeFilter by 7c, Hipo university domains and Microlink free-email-domains |
| **Free Dictionary API** (`dictionaryapi`) | `entries.get` | Dictionary API terms; source dictionary rights vary — Free Dictionary API |
| **GOV.UK Search** (`govuk-search`) | `pages.rank` | Open Government Licence v3.0 (GOV.UK content; logos and crests are excluded) — Contains public sector information licensed under the Open Government Licence v3.0. GOV.UK, Government Digital Service. |
| **Tranco** (`tranco`) | `domains.ranks` | Check Tranco and constituent list terms. — Tranco, Le Pochat et al. |
| **Wikidata** (`wikidata`) | `entities.search`, `entities.get`, `sparql.query` | CC0 structured data — Wikidata contributors |
| **Wikimedia Pageviews** (`wikimedia-pageviews`) | `articles.pageviews`, `articles.top` | CC0 1.0 (pageview data) — Wikimedia Foundation Pageviews API |
| **Wikipedia** (`wikipedia`) | `pages.search`, `pages.get` | CC BY-SA; media licenses vary by file — Wikipedia contributors |

## Data catalogs

Open-data portals and catalog adapters for finding dataset metadata and, where supported, rows.

| Provider | Capabilities | License / attribution |
|---|---|---|
| **/dare/ Research Data Repository** (`portal-dare-uol-de`) | `datasets.search` | Check the license on each dataset before reuse. — /dare/ Research Data Repository |
| **Accounting System for Healthcare Accreditation Institute (Public Organization)** (`portal-data-ha-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Accounting System for Healthcare Accreditation Institute (Public Organization) |
| **Accueil - data.maine-et-loire.fr** (`portal-data-maine-et-loire-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Accueil - data.maine-et-loire.fr |
| **Accueil — Gers-OpenData** (`portal-data-gers-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Accueil — Gers-OpenData |
| **ACFS Data Catalog** (`portal-catalog-acfs-data-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — ACFS Data Catalog |
| **Addis Ababa University Research Data Repository** (`portal-rdr-aau-edu-et`) | `datasets.search` | Check the license on each dataset before reuse. — Addis Ababa University Research Data Repository |
| **ADP - Slovenian Social Science Data Archives** (`portal-dataverse-adp-fdv-uni-lj-si`) | `datasets.search` | Check the license on each dataset before reuse. — ADP - Slovenian Social Science Data Archives |
| **AGEFMA - Open Data Formation et Emploi Martinique** (`portal-agefmad-backoffice-data4citizen-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — AGEFMA - Open Data Formation et Emploi Martinique |
| **Agence de Développement Touristique Pas-de-Calais Open data portal** (`portal-tourisme62-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Agence de Développement Touristique Pas-de-Calais Open data portal |
| **Agence Française de Développement Open data portal** (`portal-afd-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Agence Française de Développement Open data portal |
| **Agenzia ItaliaMeteo Catalogo Open Data** (`portal-dati-agenziaitaliameteo-it`) | `datasets.search` | Check the license on each dataset before reuse. — Agenzia ItaliaMeteo Catalogo Open Data |
| **Agricultural land reform office open data (Thailand)** (`portal-opendata-alro-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Agricultural land reform office open data (Thailand) |
| **AI4EC Open Data Platform** (`portal-dataverse-ai4ec-ac-cn`) | `datasets.search` | Check the license on each dataset before reuse. — AI4EC Open Data Platform |
| **Aide Publique au Developpement - Donnees ouvertes et informations** (`portal-data-aide-developpement-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Aide Publique au Developpement - Donnees ouvertes et informations |
| **AIDS Data Repository** (`portal-adr-unaids-org`) | `datasets.search` | Check the license on each dataset before reuse. — AIDS Data Repository |
| **AIGC Data Portal** (`portal-aigc-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — AIGC Data Portal |
| **Aigües de Manresa Open Data** (`portal-opendata-aiguesmanresa-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Aigües de Manresa Open Data |
| **Aix-en-Provence Open Data Portal** (`portal-aix-en-provence-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Aix-en-Provence Open Data Portal |
| **Ajman Data Portal** (`portal-data-ajman-ae`) | `datasets.search` | Check the license on each dataset before reuse. — Ajman Data Portal |
| **Akita prefecture open data** (`portal-ckan-pref-akita-lg-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Akita prefecture open data |
| **Aleia** (`portal-aleia-ibict-br`) | `datasets.search` | Check the license on each dataset before reuse. — Aleia |
| **AlgoForge Research Data Catalog** (`portal-algoforge-geoinfo-uni-bonn-de`) | `datasets.search` | Check the license on each dataset before reuse. — AlgoForge Research Data Catalog |
| **ALTERNATIVE - Environmental Toxicity Chemical Mixtures Platform** (`portal-platform-alternative-project-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ALTERNATIVE - Environmental Toxicity Chemical Mixtures Platform |
| **AmericaView Resources** (`portal-ckan-americaview-org`) | `datasets.search` | Check the license on each dataset before reuse. — AmericaView Resources |
| **AmeriGEOSS Community Platform DataHub. (BETA)** (`portal-data-amerigeoss-org`) | `datasets.search` | Check the license on each dataset before reuse. — AmeriGEOSS Community Platform DataHub. (BETA) |
| **Amnat Charoen Provincial Open Data Portal** (`portal-amnatcharoen-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Amnat Charoen Provincial Open Data Portal |
| **Analytics Core - Cancer and Aging Research Group** (`portal-embed-aging-research-group`) | `datasets.search` | Check the license on each dataset before reuse. — Analytics Core - Cancer and Aging Research Group |
| **Analyze Boston** (`portal-data-boston-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Analyze Boston |
| **Ang Thong Provincial Open Data Portal** (`portal-angthong-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ang Thong Provincial Open Data Portal |
| **Angers Loire Métropole - Open Data catalog** (`portal-data-angers-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Angers Loire Métropole - Open Data catalog |
| **ANRU - Agence Nationale pour la Rénovation Urbaine Open data** (`portal-anruopendata-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ANRU - Agence Nationale pour la Rénovation Urbaine Open data |
| **Antarctic Meteorological Research and Data Center** (`portal-amrdcdata-ssec-wisc-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Antarctic Meteorological Research and Data Center |
| **Antiresist Catalog** (`portal-antiresist-catalog-unibas-ch`) | `datasets.search` | Check the license on each dataset before reuse. — Antiresist Catalog |
| **API Annuaire de l'administration et des services publics** (`portal-api-lannuaire-service-public-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — API Annuaire de l'administration et des services publics |
| **Arca Dados** (`portal-arcadados-fiocruz-br`) | `datasets.search` | Check the license on each dataset before reuse. — Arca Dados |
| **ARCADIA Adaptation CKAN** (`portal-data-arcadia-adaptation-eu`) | `datasets.search` | Check the license on each dataset before reuse. — ARCADIA Adaptation CKAN |
| **Archivo UES** (`portal-archivo-ues-edu-sv`) | `datasets.search` | Check the license on each dataset before reuse. — Archivo UES |
| **ARCPATH Data Catalogue** (`portal-catalog-arcpath-nersc-no`) | `datasets.search` | Check the license on each dataset before reuse. — ARCPATH Data Catalogue |
| **Arctic Permafrost Geospatial Centre (APGC)** (`portal-apgc-awi-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Arctic Permafrost Geospatial Centre (APGC) |
| **ARP Research Data Repository** (`portal-repo-researchdata-hu`) | `datasets.search` | Check the license on each dataset before reuse. — ARP Research Data Repository |
| **ARTESP Portal de Dados Abertos** (`portal-dadosabertos-artesp-sp-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ARTESP Portal de Dados Abertos |
| **ASMENET OPENDATA** (`portal-opendata-asmenet-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ASMENET OPENDATA |
| **ASPAL Open Data** (`portal-aspal-opendata-consulmedia-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ASPAL Open Data |
| **ASU Library Research Data Repository** (`portal-dataverse-asu-edu`) | `datasets.search` | Check the license on each dataset before reuse. — ASU Library Research Data Repository |
| **ATC OpenData** (`portal-opendata-sbcountyatc-gov`) | `datasets.search` | Check the license on each dataset before reuse. — ATC OpenData |
| **Athens Open Data Portal** (`portal-opendata-cityofathens-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Athens Open Data Portal |
| **ATIH Data Essentiel** (`portal-data-essentiel-atih-sante-fr`) | `datasets.search` | Check the license on each dataset before reuse. — ATIH Data Essentiel |
| **atálogo de Información Estadística Pública de la Comunidad Autónoma de Cantabria** (`portal-datos-icane-es`) | `datasets.search` | Check the license on each dataset before reuse. — atálogo de Información Estadística Pública de la Comunidad Autónoma de Cantabria |
| **Auburn Open Data** (`portal-data-auburnwa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Auburn Open Data |
| **AURORA** (`portal-data-aurora-linkeddata-es`) | `datasets.search` | Check the license on each dataset before reuse. — AURORA |
| **Australian Capital Territory (ACT) Government Open Data Portal** (`portal-www-data-act-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Australian Capital Territory (ACT) Government Open Data Portal |
| **Autoridad de Cuenca Matanza Riachuelo (ACUMAR) Data Catalog** (`portal-datos-acumar-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Autoridad de Cuenca Matanza Riachuelo (ACUMAR) Data Catalog |
| **Aveyron** (`portal-opendata-aveyron-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Aveyron |
| **Ayuntamiento de Alcorcón Open Data Portal** (`portal-datosabiertos-ayto-alcorcon-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ayuntamiento de Alcorcón Open Data Portal |
| **Ayuntamiento de Encinas Reales - Datos Abiertos** (`portal-encinasreales-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Ayuntamiento de Encinas Reales - Datos Abiertos |
| **Ayuntamiento de Montoro - Datos Abiertos** (`portal-montoro-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Ayuntamiento de Montoro - Datos Abiertos |
| **B2FIND** (`portal-b2find-eudat-eu`) | `datasets.search` | Check the license on each dataset before reuse. — B2FIND |
| **Babel - Opendatasoft** (`portal-babel-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Babel - Opendatasoft |
| **Badan Pembinaan Ideologi Pancasila Open Data** (`portal-data-bpip-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Badan Pembinaan Ideologi Pancasila Open Data |
| **Bahrain Open Data Portal** (`portal-data-gov-bh`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bahrain Open Data Portal |
| **Ballarat Open Data** (`portal-ballaratopendata-org-au`) | `datasets.search` | Check the license on each dataset before reuse. — Ballarat Open Data |
| **Banco Central do Brasil Open Data Portal** (`portal-opendata-bcb-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Banco Central do Brasil Open Data Portal |
| **Banyumas Open Data** (`portal-data-banyumaskab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Banyumas Open Data |
| **Bases documentaires du ministère de l'Europe et des Affaires étrangères** (`portal-basedoc-diplomatie-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bases documentaires du ministère de l'Europe et des Affaires étrangères |
| **Bay Area Metro Open Data** (`portal-data-bayareametro-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bay Area Metro Open Data |
| **BC Data Catalogue** (`portal-catalogue-data-gov-bc-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BC Data Catalogue |
| **Belgian climate data portal** (`portal-data-portal-climatecentre-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Belgian climate data portal |
| **Belo Horizonte City Hall Open Data Portal** (`portal-dados-pbh-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Belo Horizonte City Hall Open Data Portal |
| **Bem-vindo - CascaisData - Câmara Municipal de Cascais** (`portal-dadosabertos-cascais-pt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bem-vindo - CascaisData - Câmara Municipal de Cascais |
| **Bengkulu Satu Data** (`portal-data-bengkuluprov-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bengkulu Satu Data |
| **BEP - Banque centrale de Belgique** (`portal-data-bep-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BEP - Banque centrale de Belgique |
| **Bhutan Data Sharing Platform** (`portal-admin-data-gov-bt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bhutan Data Sharing Platform |
| **Bienvenue sur le portail open data de ARES** (`portal-ares-digitalwallonia-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bienvenue sur le portail open data de ARES |
| **Big Data Institute (Public Organization), Thailand Open Data Portal** (`portal-datacatalog-bde-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Big Data Institute (Public Organization), Thailand Open Data Portal |
| **BioData.pt Data Management Portal** (`portal-dmportal-biodata-pt`) | `datasets.search` | Check the license on each dataset before reuse. — BioData.pt Data Management Portal |
| **Bioplatforms Australia Data Portal** (`portal-data-bioplatforms-com`) | `datasets.search` | Check the license on each dataset before reuse. — Bioplatforms Australia Data Portal |
| **Birdz by Veolia** (`portal-birdz-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Birdz by Veolia |
| **Birmingham City Observatory** (`portal-www-cityobservatory-birmingham-gov-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Birmingham City Observatory |
| **Blitar Regency Open Data** (`portal-opendata-blitarkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Blitar Regency Open Data |
| **Blois-Agglopolys catalog** (`portal-data-blois-agglopolys-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Blois-Agglopolys catalog |
| **Blue Mountains City Council Open Data Portal** (`portal-data-bmcc-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Blue Mountains City Council Open Data Portal |
| **BNPB Data Catalog** (`portal-data-bnpb-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BNPB Data Catalog |
| **BOAMP (Bulletin Officiel des Annonces des Marchés Publics)** (`portal-www-boamp-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BOAMP (Bulletin Officiel des Annonces des Marchés Publics) |
| **Boamp Datadila Opendatasoft Open Data Portal** (`portal-boamp-datadila-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Boamp Datadila Opendatasoft Open Data Portal |
| **BODACC (Bulletin officiel des annonces civiles et commerciales)** (`portal-www-bodacc-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BODACC (Bulletin officiel des annonces civiles et commerciales) |
| **Bondoufle** (`portal-bondoufle-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Bondoufle |
| **bonndata - Uni Bonn** (`portal-bonndata-uni-bonn-de`) | `datasets.search` | Check the license on each dataset before reuse. — bonndata - Uni Bonn |
| **Bordeaux Métropole DataHub** (`portal-scnbdx-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bordeaux Métropole DataHub |
| **Borealis, the Canadian Dataverse Repository** (`portal-borealisdata-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Borealis, the Canadian Dataverse Repository |
| **Bourges Plus Open Data Portal** (`portal-data-bourgesplus-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bourges Plus Open Data Portal |
| **Bretagne Bzh Open Data Portal** (`portal-data-bretagne-bzh`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bretagne Bzh Open Data Portal |
| **Brisbane City Council Open Data (OpenDataSoft)** (`portal-prod-brisbane-queensland-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Brisbane City Council Open Data (OpenDataSoft) |
| **BSC Dataverse** (`portal-dataverse-bsc-es`) | `datasets.search` | Check the license on each dataset before reuse. — BSC Dataverse |
| **BTS Data Inventory** (`portal-data-bts-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — BTS Data Inventory |
| **Bueng Kan Provincial Open Data Portal** (`portal-buengkan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Bueng Kan Provincial Open Data Portal |
| **Buenos Aires Data** (`portal-data-buenosaires-gob-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Buenos Aires Data |
| **Bureau of the Budget Open Data** (`portal-data-bb-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Bureau of the Budget Open Data |
| **Buri Ram Provincial Open Data Portal** (`portal-buriram-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Buri Ram Provincial Open Data Portal |
| **Bursa Metropolitan Municipality's Open Data Portal** (`portal-acikyesil-bursa-bel-tr`) | `datasets.search` | Check the license on each dataset before reuse. — Bursa Metropolitan Municipality's Open Data Portal |
| **By The Numbers - CA Local Government Financial Data** (`portal-bythenumbers-sco-ca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — By The Numbers - CA Local Government Financial Data |
| **CABI Data Repository** (`portal-datarepository-cabi-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CABI Data Repository |
| **Cadent Gas Open Data Portal** (`portal-cadentgas-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Cadent Gas Open Data Portal |
| **Cafdata** (`portal-data-caf-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cafdata |
| **Caisse Nationale d'Assurance Vieillesse (CNAV) Open data portal** (`portal-data-assuranceretraite-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Caisse Nationale d'Assurance Vieillesse (CNAV) Open data portal |
| **California Health and Human Services Open Data Portal** (`portal-data-chhs-ca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — California Health and Human Services Open Data Portal |
| **California Natural Resources Agency Open Data** (`portal-data-cnra-ca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — California Natural Resources Agency Open Data |
| **California Open Data Portal** (`portal-data-ca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — California Open Data Portal |
| **Camden City Council Open Data Portal** (`portal-data-camden-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Camden City Council Open Data Portal |
| **Camden Open Data Portal** (`portal-opendata-camden-gov-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Camden Open Data Portal |
| **Campbelltown City Council Open Data Portal** (`portal-data-campbelltown-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Campbelltown City Council Open Data Portal |
| **Canadian Watershed Information Network** (`portal-canwin-datahub-ad-umanitoba-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Canadian Watershed Information Network |
| **CANNES DATA catalog** (`portal-data-cannes-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CANNES DATA catalog |
| **Cap Atlantique - Open Data catalog** (`portal-data-capatlantique-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Cap Atlantique - Open Data catalog |
| **Capitol Data Portal** (`portal-data-capitol-texas-gov`) | `datasets.search` | Check the license on each dataset before reuse. — Capitol Data Portal |
| **Cary NC Open Data Portal** (`portal-data-carync-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cary NC Open Data Portal |
| **Cary NC Open Data Portal** (`portal-data-townofcary-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cary NC Open Data Portal |
| **Casey City Council Open Data Portal** (`portal-data-casey-vic-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — Casey City Council Open Data Portal |
| **Catalog requirements schema** (`portal-catalogo-datos-gba-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Catalog requirements schema |
| **Catalogue des data.nantesmetropole.fr** (`portal-data-nantesmetropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Catalogue des data.nantesmetropole.fr |
| **Catalogue des données ouvertes de Toulouse Metropole** (`portal-data-toulouse-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Catalogue des données ouvertes de Toulouse Metropole |
| **Catálogo de Datos Abiertos de la República Oriental del Uruguay** (`portal-catalogodatos-gub-uy`) | `datasets.search` | Check the license on each dataset before reuse. — Catálogo de Datos Abiertos de la República Oriental del Uruguay |
| **Catálogo de Datos Abiertos de Nuevo León** (`portal-catalogodatos-nl-gob-mx`) | `datasets.search` | Check the license on each dataset before reuse. — Catálogo de Datos Abiertos de Nuevo León |
| **Catálogo de datos abiertos del IBESTAT** (`portal-ibestat-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Catálogo de datos abiertos del IBESTAT |
| **Catálogo de datos de la Junta de Castilla y León** (`portal-analisis-datosabiertos-jcyl-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Catálogo de datos de la Junta de Castilla y León |
| **Catálogo de Datos Socioecológicos** (`portal-biocultural-humboldt-org-co`) | `datasets.search` | Check the license on each dataset before reuse. — Catálogo de Datos Socioecológicos |
| **CC Erdre et Gesvres Open Data** (`portal-cceg-loireatlantique-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CC Erdre et Gesvres Open Data |
| **CDP Cities, States and Regions Open Data Portal** (`portal-data-cdp-net`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CDP Cities, States and Regions Open Data Portal |
| **CEDIA Research Data Repository** (`portal-indata-cedia-edu-ec`) | `datasets.search` | Check the license on each dataset before reuse. — CEDIA Research Data Repository |
| **Center for International Forestry Research (CIFOR) Data Catalog** (`portal-data-cifor-icraf-org`) | `datasets.search` | Check the license on each dataset before reuse. — Center for International Forestry Research (CIFOR) Data Catalog |
| **Centro Brasileiro de Pesquisas Físicas - CBPF - Dateno** (`portal-dataverse-cbpf-br`) | `datasets.search` | Check the license on each dataset before reuse. — Centro Brasileiro de Pesquisas Físicas - CBPF - Dateno |
| **Centro Servizi Open Data Arionline** (`portal-centroservizi-opendata-arionline-cloud`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Centro Servizi Open Data Arionline |
| **Cesson** (`portal-cesson-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Cesson |
| **Cesson catalog** (`portal-data-ville-cesson-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Cesson catalog |
| **Chachoengsao Provincial Open Data Portal** (`portal-chachoengsao-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chachoengsao Provincial Open Data Portal |
| **Chai Nat Provincial Open Data Portal** (`portal-chainat-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chai Nat Provincial Open Data Portal |
| **Chaiyaphum Local Government Open Data Portal** (`portal-chaiyaphum-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Chaiyaphum Local Government Open Data Portal |
| **Chaiyaphum Provincial Open Data Portal** (`portal-chaiyaphum-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chaiyaphum Provincial Open Data Portal |
| **Champaign County Regional Planning Commission Data Portal** (`portal-data-ccrpc-org`) | `datasets.search` | Check the license on each dataset before reuse. — Champaign County Regional Planning Commission Data Portal |
| **Chanthaburi Local Government Open Data Portal** (`portal-chanthaburi-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chanthaburi Local Government Open Data Portal |
| **Chanthaburi Provincial Open Data Portal** (`portal-chanthaburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chanthaburi Provincial Open Data Portal |
| **chateauroux-metropole catalog** (`portal-data-chateauroux-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — chateauroux-metropole catalog |
| **Chiang Mai Local Government Open Data Portal** (`portal-chiangmai-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Chiang Mai Local Government Open Data Portal |
| **Chiang Mai Provincial Open Data Portal** (`portal-chiangmai-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Chiang Mai Provincial Open Data Portal |
| **Chiang Mai University Open Data** (`portal-opendata-cmu-ac-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chiang Mai University Open Data |
| **Chiang Rai Local Government Open Data Portal** (`portal-chiangrai-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Chiang Rai Local Government Open Data Portal |
| **Chiang Rai Provincial Open Data Portal** (`portal-chiangrai-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chiang Rai Provincial Open Data Portal |
| **Chicago, Il Open Data** (`portal-data-cityofchicago-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chicago, Il Open Data |
| **China Data Lab** (`portal-dataverse-chinadatalab-sdsc-edu`) | `datasets.search` | Check the license on each dataset before reuse. — China Data Lab |
| **Chon Buri Local Government Open Data Portal** (`portal-chonburi-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chon Buri Local Government Open Data Portal |
| **Chon Buri Provincial Open Data Portal** (`portal-chonburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chon Buri Provincial Open Data Portal |
| **Chorizo Project - Food Loss and Waste datahub** (`portal-chorizo-marinespeed-org`) | `datasets.search` | Check the license on each dataset before reuse. — Chorizo Project - Food Loss and Waste datahub |
| **CHRR CKAN** (`portal-data-chrr-ohio-state-edu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CHRR CKAN |
| **CHRR HCS Repository** (`portal-hcs-chrr-ohio-state-edu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CHRR HCS Repository |
| **Chumphon Local Government Open Data Portal** (`portal-chumphon-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Chumphon Local Government Open Data Portal |
| **Chumphon Provincial Open Data Portal** (`portal-chumphon-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Chumphon Provincial Open Data Portal |
| **CIDACS Dataverse** (`portal-dataverse-cidacs-org`) | `datasets.search` | Check the license on each dataset before reuse. — CIDACS Dataverse |
| **CIFS Data Catalog** (`portal-opendata-cifs-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CIFS Data Catalog |
| **CIGA Dados** (`portal-dados-ciga-sc-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — CIGA Dados |
| **CIGETS - Dados Públicos** (`portal-dados-face-ufg-br`) | `datasets.search` | Check the license on each dataset before reuse. — CIGETS - Dados Públicos |
| **Cincinnati Open Data Portal – Tyler Data & Insights** (`portal-data-cincinnati-oh-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cincinnati Open Data Portal – Tyler Data & Insights |
| **CIOOS Pacific Data Catalogue** (`portal-catalogue-cioospacific-ca`) | `datasets.search` | Check the license on each dataset before reuse. — CIOOS Pacific Data Catalogue |
| **CIOOS/SIOOC Data catalogue** (`portal-catalogue-cioos-ca`) | `datasets.search` | Check the license on each dataset before reuse. — CIOOS/SIOOC Data catalogue |
| **Cities2030 data repository** (`portal-cities2030-repository-gisai-eu`) | `datasets.search` | Check the license on each dataset before reuse. — Cities2030 data repository |
| **City Data** (`portal-citydata-ada-unsw-edu-au`) | `datasets.search` | Check the license on each dataset before reuse. — City Data |
| **City Data Hub – City of Austin** (`portal-datahub-austintexas-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City Data Hub – City of Austin |
| **City of Alpharetta Open Data** (`portal-alpharetta-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Alpharetta Open Data |
| **City of Atlanta Financial Data Portal** (`portal-atlanta-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Atlanta Financial Data Portal |
| **City of Ballarat Data Exchange** (`portal-data-ballarat-vic-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Ballarat Data Exchange |
| **City of Berkeley Open Data Portal** (`portal-data-cityofberkeley-info`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Berkeley Open Data Portal |
| **City of Birmingham Open Data** (`portal-data-birminghamal-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Birmingham Open Data |
| **City of Bloomington Open Data Portal** (`portal-data-bloomington-in-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Bloomington Open Data Portal |
| **City of Calgary Open Data Portal** (`portal-data-calgary-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Calgary Open Data Portal |
| **City of Camas Open Data Portal** (`portal-performance-cityofcamas-us`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Camas Open Data Portal |
| **City of Cambridge, MA Open Data Catalog** (`portal-data-cambridgema-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Cambridge, MA Open Data Catalog |
| **City of Cape Coral Open Finance** (`portal-capecoral-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Cape Coral Open Finance |
| **City of Denton Open Data** (`portal-data-cityofdenton-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Denton Open Data |
| **City of Dubuque Open Data** (`portal-dubuque-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Dubuque Open Data |
| **City of Edmonton Open Data Portal** (`portal-data-edmonton-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Edmonton Open Data Portal |
| **City of Fort Lauderdale Police Department – Performance Management – City of Fort Lauderdale Police Department** (`portal-fortlauderdale-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Fort Lauderdale Police Department – Performance Management – City of Fort Lauderdale Police Department |
| **City of Greater Geelong data exchange** (`portal-www-geelongdataexchange-com-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Greater Geelong data exchange |
| **City of Indio Open Finance** (`portal-indio-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Indio Open Finance |
| **City of Janesville Open Data Portal** (`portal-performance-ci-janesville-wi-us`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Janesville Open Data Portal |
| **City of Kirkland Open Data** (`portal-kirklandwa-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Kirkland Open Data |
| **City of Laramie Open Data** (`portal-cityoflaramie-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Laramie Open Data |
| **City of Long Beach Open Data Portal** (`portal-data-longbeach-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Long Beach Open Data Portal |
| **City of Melbourne Open Data Portal** (`portal-data-melbourne-vic-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Melbourne Open Data Portal |
| **City of Mesa GIS Data Portal** (`portal-data-mesaaz-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Mesa GIS Data Portal |
| **City of Mesa Internal Performance Portal** (`portal-citydata-mesaaz-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Mesa Internal Performance Portal |
| **City of Mexico (CDMX) Open Data Portal** (`portal-cdmx-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — City of Mexico (CDMX) Open Data Portal |
| **City of Milwaukee Open Data Portal** (`portal-data-milwaukee-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Milwaukee Open Data Portal |
| **City of Norfolk Data – Open Data Portal - City of Norfolk, VA Open Data** (`portal-data-norfolk-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Norfolk Data – Open Data Portal - City of Norfolk, VA Open Data |
| **City of Oakland Open Data Platform** (`portal-data-oaklandca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Oakland Open Data Platform |
| **City of Orlando Open Data Portal** (`portal-data-cityoforlando-net`) | `datasets.search` | Check the license on each dataset before reuse. — City of Orlando Open Data Portal |
| **City of Paris Open data portal** (`portal-dashboard-paris`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Paris Open data portal |
| **City of Phoenix Open Data** (`portal-phoenixopendata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Phoenix Open Data |
| **City of Plano – Open Data Portal** (`portal-dashboard-plano-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Plano – Open Data Portal |
| **City of Pompano Beach Open Data Portal** (`portal-data-pompanobeachfl-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Pompano Beach Open Data Portal |
| **City of Port Phillip Open Data** (`portal-portphillip-mav-technology-geelongvic-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Port Phillip Open Data |
| **City of Potsdam Open Data Portal** (`portal-opendata-potsdam-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Potsdam Open Data Portal |
| **City of Providence Open Data Portal** (`portal-data-providenceri-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Providence Open Data Portal |
| **City of Salinas Open Data** (`portal-cityofsalinas-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Salinas Open Data |
| **City of San Antonio Open Data** (`portal-data-sanantonio-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of San Antonio Open Data |
| **City of Sioux Falls Open Data** (`portal-siouxfalls-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Sioux Falls Open Data |
| **City of Tampa FL Open Data** (`portal-opendata-tampa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Tampa FL Open Data |
| **City of Timisoara open data portal** (`portal-data-primariatm-ro`) | `datasets.search` | Check the license on each dataset before reuse. — City of Timisoara open data portal |
| **City of Toronto Open Data Portal** (`portal-ckan0-cf-opendata-inter-prod-toronto-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Toronto Open Data Portal |
| **City of Vancouver Open Data Portal** (`portal-opendata-vancouver-ca`) | `datasets.search` | Check the license on each dataset before reuse. — City of Vancouver Open Data Portal |
| **City of West Hollywood Open Data Catalog** (`portal-data-weho-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of West Hollywood Open Data Catalog |
| **City of Winnipeg Open Data Catalogue** (`portal-data-winnipeg-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — City of Winnipeg Open Data Catalogue |
| **CivicData/Accela Open Data Portal** (`portal-civicdata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CivicData/Accela Open Data Portal |
| **CKAN - Research Data Management** (`portal-ckan-fdm-uni-greifswald-de`) | `datasets.search` | Check the license on each dataset before reuse. — CKAN - Research Data Management |
| **CKAN Badan Penyelengara Jaminan Produk Halal** (`portal-ckan-halal-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — CKAN Badan Penyelengara Jaminan Produk Halal |
| **CKAN Kabupaten Sampang** (`portal-ckan-sampangkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — CKAN Kabupaten Sampang |
| **CKAN Multimedia Gdansk** (`portal-ckan-multimediagdansk-pl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CKAN Multimedia Gdansk |
| **CKAN Open Data Prešov** (`portal-data-presov-sk`) | `datasets.search` | Check the license on each dataset before reuse. — CKAN Open Data Prešov |
| **CKAN open-data portals** (`ckan`) | `packages.search`, `packages.get`, `datastore.search` | Dataset-specific licenses; CKAN portal terms apply — CKAN portal publisher |
| **CKAN UrbanStack** (`portal-ckan-urbanstack-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CKAN UrbanStack |
| **CKAN Ísland.is** (`portal-ckan-island-is`) | `datasets.search` | Check the license on each dataset before reuse. — CKAN Ísland.is |
| **CLARIAH Media Suite Data Catalog** (`portal-mediasuitedata-clariah-nl`) | `datasets.search` | Check the license on each dataset before reuse. — CLARIAH Media Suite Data Catalog |
| **Clatsop County Open Finance** (`portal-clatsop-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Clatsop County Open Finance |
| **Clermont County Open Data** (`portal-opendata-clermontauditor-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Clermont County Open Data |
| **Climateverse India** (`portal-india-climateverse-net`) | `datasets.search` | Check the license on each dataset before reuse. — Climateverse India |
| **CNMC Data** (`portal-catalogodatos-cnmc-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CNMC Data |
| **CNR-IBE Data Catalogue (SLAPIS SAHEL)** (`portal-catalog-ibe-cnr-it`) | `datasets.search` | Check the license on each dataset before reuse. — CNR-IBE Data Catalogue (SLAPIS SAHEL) |
| **CNSA Data Autonomie** (`portal-cnsa-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CNSA Data Autonomie |
| **COAT Data Portal** (`portal-data-coat-no`) | `datasets.search` | Check the license on each dataset before reuse. — COAT Data Portal |
| **Code for Cary OpenDataSoft Portal catalog** (`portal-codeforcary-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Code for Cary OpenDataSoft Portal catalog |
| **Code for Croatia Data Portal catalog** (`portal-codeforcroatia-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Code for Croatia Data Portal catalog |
| **Code for Heilbronn - CKAN** (`portal-ckan-cfhn-it`) | `datasets.search` | Check the license on each dataset before reuse. — Code for Heilbronn - CKAN |
| **Code For Tulsa Data Catalog** (`portal-codefortulsa-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Code For Tulsa Data Catalog |
| **Cohesion Open Data** (`portal-cohesiondata-ec-europa-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cohesion Open Data |
| **College Station - Open Data – CSTX Open Data** (`portal-data-cstx-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — College Station - Open Data – CSTX Open Data |
| **Colorado Information Marketplace** (`portal-data-colorado-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Colorado Information Marketplace |
| **Colorado Springs Open Data Catalog** (`portal-data-coloradosprings-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Colorado Springs Open Data Catalog |
| **Colorado Springs Police Department Open Data** (`portal-policedata-coloradosprings-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Colorado Springs Police Department Open Data |
| **Columbia Basin Water Hub Data Catalog** (`portal-data-cbwaterhub-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Columbia Basin Water Hub Data Catalog |
| **Combs-la-Ville** (`portal-combslaville-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Combs-la-Ville |
| **Combs-la-Ville - Open Data** (`portal-data-combs-la-ville-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Combs-la-Ville - Open Data |
| **Community Organization Development Institute open data``** (`portal-gdcatalog-codi-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Community Organization Development Institute open data`` |
| **Comune di Ferrara Open Data Portal** (`portal-dati-comune-fe-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Comune di Ferrara Open Data Portal |
| **Comune di Rimini Open Data Portal** (`portal-dati-comune-rimini-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Comune di Rimini Open Data Portal |
| **Connecticut Open Data** (`portal-data-ct-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Connecticut Open Data |
| **Conseil départemental de l'Isère Open data portal** (`portal-opendata-isere-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Conseil départemental de l'Isère Open data portal |
| **Consip Opendata** (`portal-dati-consip-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Consip Opendata |
| **Constitutional Court Open Data** (`portal-opendata-constitutionalcourt-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Constitutional Court Open Data |
| **Cook County Government Open Data** (`portal-datacatalog-cookcountyil-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cook County Government Open Data |
| **Cook County Open Data Catalog** (`portal-cookcounty-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cook County Open Data Catalog |
| **Cook County, Illinois Open Data Portal** (`portal-performance-cookcountyil-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cook County, Illinois Open Data Portal |
| **CORA. Research Data Repository (RDR)** (`portal-dataverse-csuc-cat`) | `datasets.search` | Check the license on each dataset before reuse. — CORA. Research Data Repository (RDR) |
| **Corbeil-Essonnes Grand Paris Sud Open Data** (`portal-corbeil-essonnes-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Corbeil-Essonnes Grand Paris Sud Open Data |
| **Corona-Open Data** (`portal-corona-open-data-ckan-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Corona-Open Data |
| **County of Marin Open Data Portal** (`portal-data-marincounty-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — County of Marin Open Data Portal |
| **County of Santa Clara Open Data Portal** (`portal-data-sccgov-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — County of Santa Clara Open Data Portal |
| **County of Sonoma – Open Data – Open Data – Sonoma County** (`portal-data-sonomacounty-ca-gov`) | `datasets.search` | Check the license on each dataset before reuse. — County of Sonoma – Open Data – Open Data – Sonoma County |
| **CountyStat – Prince George's CountyStat – CountyStat – Prince George's County** (`portal-performance-princegeorgescountymd-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — CountyStat – Prince George's CountyStat – CountyStat – Prince George's County |
| **Courts of Justice Data Catalog** (`portal-opendata-coj-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Courts of Justice Data Catalog |
| **COVID-19 Buffalo, NY Data Catalog** (`portal-covid19-buffalony-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — COVID-19 Buffalo, NY Data Catalog |
| **CQH Quantitative History Dataverse** (`portal-qhdb-hku-hk`) | `datasets.search` | Check the license on each dataset before reuse. — CQH Quantitative History Dataverse |
| **CRFM Data Portal** (`portal-portal-crfm-int`) | `datasets.search` | Check the license on each dataset before reuse. — CRFM Data Portal |
| **Croatia Open Data Portal** (`portal-data-gov-hr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Croatia Open Data Portal |
| **CryptoData Hub** (`portal-cryptodata-center`) | `datasets.search` | Check the license on each dataset before reuse. — CryptoData Hub |
| **CSDA Dataverse** (`portal-archivdv-soc-cas-cz`) | `datasets.search` | Check the license on each dataset before reuse. — CSDA Dataverse |
| **CTHRU - Massachusetts Financial Transparency** (`portal-cthru-data-socrata-com`) | `datasets.search` | Check the license on each dataset before reuse. — CTHRU - Massachusetts Financial Transparency |
| **Cuenca en Datos** (`portal-cuencaendatos-cuenca-gob-ec`) | `datasets.search` | Check the license on each dataset before reuse. — Cuenca en Datos |
| **CUHK Research Data Repository** (`portal-researchdata-cuhk-edu-hk`) | `datasets.search` | Check the license on each dataset before reuse. — CUHK Research Data Repository |
| **Cumberland City Council Open Data** (`portal-data-cumberland-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cumberland City Council Open Data |
| **Cyprus National Access Point** (`portal-www-traffic4cyprus-org-cy`) | `datasets.search` | Check the license on each dataset before reuse. — Cyprus National Access Point |
| **Córdoba Datos** (`portal-cbadatos-com-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Córdoba Datos |
| **Cổng dữ liệu mở Cao Bằng** (`portal-dulieumo-caobang-gov-vn`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Cổng dữ liệu mở Cao Bằng |
| **D2ET Open Science Portal** (`portal-d2et-openscience-list-lu`) | `datasets.search` | Check the license on each dataset before reuse. — D2ET Open Science Portal |
| **Dades Obertes - Transparència Catalunya** (`portal-analisi-transparenciacatalunya-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dades Obertes - Transparència Catalunya |
| **Dados Abertos - Agência Nacional de Energia Elétrica (ANEEL)** (`portal-dadosabertos-aneel-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos - Agência Nacional de Energia Elétrica (ANEEL) |
| **Dados Abertos - POA** (`portal-dadosabertos-poa-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos - POA |
| **Dados Abertos - UFPB** (`portal-dadosabertos-ufpb-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos - UFPB |
| **Dados Abertos - UFSCar** (`portal-dados-ufscar-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos - UFSCar |
| **Dados Abertos CIMVDL** (`portal-dadosabertos-cimvdl-pt`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos CIMVDL |
| **Dados Abertos da UFBA** (`portal-dados-ufba-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos da UFBA |
| **Dados Abertos da UFC** (`portal-dados-ufc-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos da UFC |
| **Dados Abertos da UFG** (`portal-dados-ufg-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos da UFG |
| **Dados Abertos da UFMG** (`portal-dados-ufmg-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos da UFMG |
| **Dados Abertos da UFMS** (`portal-dadosabertos-ufms-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos da UFMS |
| **Dados Abertos da UFPA** (`portal-dados-ufpa-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos da UFPA |
| **Dados Abertos da UFPE** (`portal-dados-ufpe-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos da UFPE |
| **Dados Abertos da UFRB** (`portal-dados-ufrb-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos da UFRB |
| **Dados Abertos da UFV** (`portal-dados-ufv-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos da UFV |
| **Dados Abertos da UnB** (`portal-dados-unb-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos da UnB |
| **Dados Abertos de Ouro Preto** (`portal-dados-ouropreto-mg-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos de Ouro Preto |
| **Dados Abertos do CEFET/RJ** (`portal-dados-cefet-rj-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos do CEFET/RJ |
| **Dados Abertos do Ibict** (`portal-dados-ibict-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos do Ibict |
| **Dados Abertos do Ministério de Minas e Energia** (`portal-dadosabertos-mme-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos do Ministério de Minas e Energia |
| **Dados Abertos do Ministério do Turismo** (`portal-dados-turismo-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos do Ministério do Turismo |
| **Dados Abertos Espírito Santo** (`portal-dados-es-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos Espírito Santo |
| **Dados Abertos IFBA** (`portal-dadosabertos-ifba-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos IFBA |
| **Dados Abertos IFSC** (`portal-dados-ifsc-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos IFSC |
| **Dados Abertos ONS** (`portal-dados-ons-org-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos ONS |
| **Dados Abertos Rio Grande do Sul** (`portal-dados-rs-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos Rio Grande do Sul |
| **Dados Abertos SP** (`portal-dadosabertos-sp-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos SP |
| **Dados Abertos TCE-RS** (`portal-dados-tce-rs-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos TCE-RS |
| **Dados Abertos UFCSPA** (`portal-dados-ufcspa-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos UFCSPA |
| **Dados Abertos UFDPar** (`portal-dadosabertos-ufdpar-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos UFDPar |
| **Dados Abertos UFERSA** (`portal-dadosabertos-ufersa-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos UFERSA |
| **Dados Abertos UFGD** (`portal-dadosabertos-ufgd-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados Abertos UFGD |
| **Dados Abertos – IFC** (`portal-dadosabertos-ifc-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos – IFC |
| **Dados Abertos – LNCC** (`portal-dados-lncc-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados Abertos – LNCC |
| **DADOS IPB** (`portal-dados-ipb-pt`) | `datasets.search` | Check the license on each dataset before reuse. — DADOS IPB |
| **Dados SC** (`portal-dados-sc-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados SC |
| **Dados UFF** (`portal-dados-uff-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dados UFF |
| **Dados UFS** (`portal-dados-ufs-br`) | `datasets.search` | Check the license on each dataset before reuse. — Dados UFS |
| **DALIA - Dati Aperti bibLIoteca Area bologna** (`portal-dalia-bo-cnr-it`) | `datasets.search` | Check the license on each dataset before reuse. — DALIA - Dati Aperti bibLIoteca Area bologna |
| **Dallas, Tx Open Data** (`portal-www-dallasopendata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dallas, Tx Open Data |
| **Dane Badawcze UW** (`portal-danebadawcze-uw-edu-pl`) | `datasets.search` | Check the license on each dataset before reuse. — Dane Badawcze UW |
| **DANS Data Station Archaeology** (`portal-archaeology-datastations-nl`) | `datasets.search` | Check the license on each dataset before reuse. — DANS Data Station Archaeology |
| **DANS Data Station Life Sciences** (`portal-lifesciences-datastations-nl`) | `datasets.search` | Check the license on each dataset before reuse. — DANS Data Station Life Sciences |
| **DANS Data Station Physical and Technical Sciences** (`portal-phys-techsciences-datastations-nl`) | `datasets.search` | Check the license on each dataset before reuse. — DANS Data Station Physical and Technical Sciences |
| **DANS Data Station Social Sciences and Humanities** (`portal-ssh-datastations-nl`) | `datasets.search` | Check the license on each dataset before reuse. — DANS Data Station Social Sciences and Humanities |
| **DANUBIUS-RI Data Portal** (`portal-data-danubius-ri-eu`) | `datasets.search` | Check the license on each dataset before reuse. — DANUBIUS-RI Data Portal |
| **DaRUS - Data Repository of the University of Stuttgart** (`portal-darus-uni-stuttgart-de`) | `datasets.search` | Check the license on each dataset before reuse. — DaRUS - Data Repository of the University of Stuttgart |
| **Das Datenportal für Deutschland Open Government** (`portal-www-govdata-de`) | `datasets.search` | Check the license on each dataset before reuse. — Das Datenportal für Deutschland Open Government |
| **DASH Search** (`portal-data-ucar-edu`) | `datasets.search` | Check the license on each dataset before reuse. — DASH Search |
| **DASSI - Data Archive for Social Sciences in Italy** (`portal-data-dassi-archive-it`) | `datasets.search` | Check the license on each dataset before reuse. — DASSI - Data Archive for Social Sciences in Italy |
| **Data ameli catalog** (`portal-data-ameli-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data ameli catalog |
| **data ANR** (`portal-dataanr-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — data ANR |
| **Data Belitung Timur** (`portal-data-beltim-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Belitung Timur |
| **Data Catalog at Opendatasoft** (`portal-data-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Data Catalog at Opendatasoft |
| **Data catalog for El Hierro** (`portal-datosabiertos-elhierro-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data catalog for El Hierro |
| **Data Catalog of Coudray-Montceaux** (`portal-data-coudray-montceaux-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Catalog of Coudray-Montceaux |
| **Data catalog of the City of Mendoza** (`portal-datos-ciudaddemendoza-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data catalog of the City of Mendoza |
| **Data catalog system Fiscal Policy Office** (`portal-catalog-fpo-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data catalog system Fiscal Policy Office |
| **Data Economie — Ministère de l’Économie, des Finances et de la Souveraineté industrielle et numérique** (`portal-data-economie-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Economie — Ministère de l’Économie, des Finances et de la Souveraineté industrielle et numérique |
| **Data ES - Ministère des Sports** (`portal-equipements-sports-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data ES - Ministère des Sports |
| **Data Insights Platform** (`portal-smart-darwin-nt-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Insights Platform |
| **Data Kendal Kabupaten** (`portal-data-kendalkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Data Kendal Kabupaten |
| **Data Midsouth** (`portal-datamidsouth-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Midsouth |
| **Data Mons** (`portal-opendata-mons-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data Mons |
| **DATA Métropole Aix-Marseille Provence catalog** (`portal-data-ampmetropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DATA Métropole Aix-Marseille Provence catalog |
| **Data Portal on English-Speaking Quebec** (`portal-desq-quescren-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Data Portal on English-Speaking Quebec |
| **Data repository of BIRA-IASB** (`portal-data-aeronomie-be`) | `datasets.search` | Check the license on each dataset before reuse. — Data repository of BIRA-IASB |
| **Data SDI Bangka** (`portal-manajemen-satudata-bangka-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Data SDI Bangka |
| **Data smart city Sapporo** (`portal-ckan-pf-sapporo-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data smart city Sapporo |
| **Data Statistik Sektoral Ponorogo** (`portal-statistik-ponorogo-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Data Statistik Sektoral Ponorogo |
| **Data Terbuka - Kabupaten Tegal** (`portal-data-tegalkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Data Terbuka - Kabupaten Tegal |
| **Data vaccin Covid catalog** (`portal-datavaccin-covid-ameli-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data vaccin Covid catalog |
| **Data Vendôme–Territoires Vendômois** (`portal-vendome-catv41-centrevaldeloire-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Data Vendôme–Territoires Vendômois |
| **Data WA Catalogue** (`portal-catalogue-data-wa-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data WA Catalogue |
| **Data – Celebrating Cities – Open Data Portal** (`portal-celebratingcities-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data – Celebrating Cities – Open Data Portal |
| **Data – Centers for Disease Control and Prevention - CDC** (`portal-data-cdc-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data – Centers for Disease Control and Prevention - CDC |
| **Data+AI Lab Dataverse** (`portal-dataverse-data-ai-lab-nl`) | `datasets.search` | Check the license on each dataset before reuse. — Data+AI Lab Dataverse |
| **DATA.DREES catalog** (`portal-data-drees-solidarites-sante-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DATA.DREES catalog |
| **data.europa.eu** (`data-europa`) | `datasets.search` | European Union open data; dataset licenses vary — data.europa.eu / Publications Office of the European Union |
| **data.gouv.fr** (`data-gouv-fr`) | `datasets.search` | Licence Ouverte 2.0 / dataset licenses vary — data.gouv.fr / Etalab |
| **Data.gov (United States)** (`data-gov`) | `datasets.search` | U.S. Government public data; dataset licenses vary — Data.gov / U.S. General Services Administration |
| **Data.maugescommunaute.fr catalog** (`portal-data-maugescommunaute-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data.maugescommunaute.fr catalog |
| **data.nimes-metropole catalog** (`portal-data-nimes-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — data.nimes-metropole catalog |
| **Data.NSW (CKAN)** (`portal-data-nsw-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — Data.NSW (CKAN) |
| **Data.vendee.fr catalog** (`portal-data-vendee-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Data.vendee.fr catalog |
| **data.wprdc.org (Western Pennsylvania Regional Data Center)** (`portal-data-wprdc-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — data.wprdc.org (Western Pennsylvania Regional Data Center) |
| **data.wu.ac.at Portal** (`portal-data-wu-ac-at`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — data.wu.ac.at Portal |
| **Data4Citizen open data** (`portal-data-data4citizen-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Data4Citizen open data |
| **data64 catalog** (`portal-data-le64-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — data64 catalog |
| **DataBFC - Plateforme CKAN** (`portal-ckan2-data-arnia-bfc-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DataBFC - Plateforme CKAN |
| **DataDares** (`portal-data-dares-travail-emploi-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DataDares |
| **DataDOI.ee - University of Tartu Research Data Repository** (`portal-datadoi-ee`) | `datasets.search` | Check the license on each dataset before reuse. — DataDOI.ee - University of Tartu Research Data Repository |
| **DataGNV - Gainesville's Open Data Portal** (`portal-data-cityofgainesville-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DataGNV - Gainesville's Open Data Portal |
| **DataHub Bordeaux Métropole** (`portal-datahub-bordeaux-metropole-fr`) | `datasets.search` | Check the license on each dataset before reuse. — DataHub Bordeaux Métropole |
| **DataMX Open Data Portal** (`portal-datamx-io`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DataMX Open Data Portal |
| **DataNormandie** (`portal-prd-ckan-normandie-data4citizen-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DataNormandie |
| **DataPB** (`portal-dataverse-ideal-ufpb-br`) | `datasets.search` | Check the license on each dataset before reuse. — DataPB |
| **DataSpace@HKUST** (`portal-dataspace-hkust-edu-hk`) | `datasets.search` | Check the license on each dataset before reuse. — DataSpace@HKUST |
| **Datastro, an open data portal about astronomy** (`portal-www-datastro-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datastro, an open data portal about astronomy |
| **Dataverse at Dartmouth** (`portal-dataverse-dartmouth-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Dataverse at Dartmouth |
| **Dataverse e-cienciaDatos** (`portal-edatos-consorciomadrono-es`) | `datasets.search` | Check the license on each dataset before reuse. — Dataverse e-cienciaDatos |
| **Dataverse Lib NYCU (National Yang Ming Chiao Tung University)** (`portal-dataverse-lib-nycu-edu-tw`) | `datasets.search` | Check the license on each dataset before reuse. — Dataverse Lib NYCU (National Yang Ming Chiao Tung University) |
| **DataverseLV** (`portal-dv-dataverse-lv`) | `datasets.search` | Check the license on each dataset before reuse. — DataverseLV |
| **DataverseNL Research Data Repository** (`portal-dataverse-nl`) | `datasets.search` | Check the license on each dataset before reuse. — DataverseNL Research Data Repository |
| **DataverseUA** (`portal-opendata-nas-gov-ua`) | `datasets.search` | Check the license on each dataset before reuse. — DataverseUA |
| **datazONE** (`portal-www-thedatazone-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — datazONE |
| **Daten Fahrplanauskunft öV Schweiz** (`portal-data-oev-info-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Daten Fahrplanauskunft öV Schweiz |
| **daten.bw - Das Datenportal für Baden-Württemberg** (`portal-www-daten-bw-de`) | `datasets.search` | Check the license on each dataset before reuse. — daten.bw - Das Datenportal für Baden-Württemberg |
| **Datenportal Basel-Stadt** (`portal-data-bs-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datenportal Basel-Stadt |
| **Datenportal des Kantons Schwyz** (`portal-data-sz-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datenportal des Kantons Schwyz |
| **Datenportal Kanton Graubünden** (`portal-data-gr-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datenportal Kanton Graubünden |
| **Datenportal Kantons Basel-Landschaft** (`portal-data-bl-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datenportal Kantons Basel-Landschaft |
| **DATICE Dataverse** (`portal-gagnis-hi-is`) | `datasets.search` | Check the license on each dataset before reuse. — DATICE Dataverse |
| **DATOS - Municipalidad de Lobería** (`portal-datos-loberia-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — DATOS - Municipalidad de Lobería |
| **Datos abiertos - Facultad de Ingeniería USAC** (`portal-datosabiertos-ingenieria-usac-edu-gt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos - Facultad de Ingeniería USAC |
| **Datos abiertos - Las Torres de Cotillas** (`portal-datosabiertos-lastorresdecotillas-es`) | `datasets.search` | Check the license on each dataset before reuse. — Datos abiertos - Las Torres de Cotillas |
| **Datos abiertos - San Lorenzo de El Escorial** (`portal-datosabiertos-aytosanlorenzo-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos - San Lorenzo de El Escorial |
| **Datos Abiertos Autoridad Portuaria de Cartagena** (`portal-datosabiertos-apc-gob-es`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Autoridad Portuaria de Cartagena |
| **Datos Abiertos Autoridad Portuaria Santa Cruz de Tenerife** (`portal-ckan-puertosdetenerife-org`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Autoridad Portuaria Santa Cruz de Tenerife |
| **Datos Abiertos Ayuntamiento de Avilés** (`portal-datos-aviles-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Ayuntamiento de Avilés |
| **Datos abiertos Ayuntamiento de Málaga** (`portal-datosabiertos-malaga-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos Ayuntamiento de Málaga |
| **Datos Abiertos BCIE** (`portal-datosabiertos-bcie-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos BCIE |
| **Datos Abiertos Bogotá** (`portal-datosabiertos-bogota-gov-co`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Bogotá |
| **Datos Abiertos Cali** (`portal-datos-cali-gov-co`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Cali |
| **Datos Abiertos Catamarca Capital** (`portal-datos-catamarcaciudad-gob-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Catamarca Capital |
| **Datos Abiertos Chiclana** (`portal-datosabiertos-chiclana-es`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Chiclana |
| **Datos Abiertos CNBS** (`portal-datos-cnbs-gob-hn`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos CNBS |
| **Datos Abiertos Colombia** (`portal-www-datos-gov-co`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Colombia |
| **Datos abiertos Confederación Hidrográfica del Duero** (`portal-datos-chduero-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos Confederación Hidrográfica del Duero |
| **Datos Abiertos CONRED** (`portal-datos-conred-gob-gt`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos CONRED |
| **Datos Abiertos de Desarrollo Productivo** (`portal-datos-produccion-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos de Desarrollo Productivo |
| **Datos abiertos de Entre Rios** (`portal-datos-entrerios-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Datos abiertos de Entre Rios |
| **Datos abiertos de la Secretaría de Transporte** (`portal-datos-transporte-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos de la Secretaría de Transporte |
| **Datos Abiertos de Panamá** (`portal-www-datosabiertos-gob-pa`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos de Panamá |
| **Datos Abiertos del Ayuntamiento de Alcobendas** (`portal-datos-alcobendas-org`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos del Ayuntamiento de Alcobendas |
| **Datos Abiertos del Ente Nacional Regulador del Gas** (`portal-transparencia-enargas-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos del Ente Nacional Regulador del Gas |
| **Datos Abiertos del Ministerio del Interior** (`portal-datos-mininterior-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos del Ministerio del Interior |
| **Datos Abiertos del Municipio de Veracruz** (`portal-datos-veracruzmunicipio-gob-mx`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos del Municipio de Veracruz |
| **Datos abiertos e información interesante de Alcoy** (`portal-opendata-alcoi-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos abiertos e información interesante de Alcoy |
| **Datos Abiertos INE Guatemala** (`portal-datos-ine-gob-gt`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos INE Guatemala |
| **Datos Abiertos Mendoza** (`portal-datosabiertos-mendoza-gov-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Mendoza |
| **Datos Abiertos Ministerio de Finanzas Públicas Guatemala** (`portal-datos-minfin-gob-gt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Ministerio de Finanzas Públicas Guatemala |
| **Datos abiertos Montilla** (`portal-montilla-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Datos abiertos Montilla |
| **Datos Abiertos MSPAS Guatemala** (`portal-datosabiertos-mspas-gob-gt`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos MSPAS Guatemala |
| **Datos Abiertos Posadas** (`portal-posadas-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Posadas |
| **Datos Abiertos Río Tercero** (`portal-datos-riotercero-gob-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos Río Tercero |
| **Datos Abiertos Valle del Cauca** (`portal-datosabiertos-valledelcauca-gov-co`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Valle del Cauca |
| **Datos Abiertos Venado Tuerto** (`portal-datos-abiertos-venadotuerto-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Abiertos Venado Tuerto |
| **Datos Abiertos – Gobierno Local de El Guarco** (`portal-datosabiertos-muniguarco-go-cr`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Abiertos – Gobierno Local de El Guarco |
| **Datos Agricultura, Ganaderia y Pesca** (`portal-datos-magyp-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Datos Agricultura, Ganaderia y Pesca |
| **Datos de Investigación UC** (`portal-datosinvestigacion-repositorio-uc-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Datos de Investigación UC |
| **Datos Jesús María** (`portal-datos-jesusmaria-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Datos Jesús María |
| **Datos para Resiliencia** (`portal-datospararesiliencia-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Datos para Resiliencia |
| **datos.csjn.gov.ar (Corte Suprema de Justicia de la Nación)** (`portal-datos-csjn-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — datos.csjn.gov.ar (Corte Suprema de Justicia de la Nación) |
| **datos.gob.es** (`datos-gob-es`) | `datasets.search` | Spanish public-sector information terms; dataset licenses vary — datos.gob.es |
| **DCOR Open Data Portal** (`portal-dcor-mpl-mpg-de`) | `datasets.search` | Check the license on each dataset before reuse. — DCOR Open Data Portal |
| **DeiC Dataverse** (`portal-dataverse-deic-dk`) | `datasets.search` | Check the license on each dataset before reuse. — DeiC Dataverse |
| **Delaware Open Data Portal Published Assets** (`portal-data-delaware-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Delaware Open Data Portal Published Assets |
| **DEMIA Data Space CKAN** (`portal-ckan-demia-ds-bisite-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DEMIA Data Space CKAN |
| **depa Open Data** (`portal-opendata-depa-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — depa Open Data |
| **departement41 catalog** (`portal-data-departement41-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — departement41 catalog |
| **Department Herault Open data portal** (`portal-www-herault-data-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department Herault Open data portal |
| **Department of Agriculture, Food and the Marine Open Data Portal** (`portal-opendata-agriculture-gov-ie`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department of Agriculture, Food and the Marine Open Data Portal |
| **Department of Airports Government Data Catalog** (`portal-gdcatalog-airports-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Department of Airports Government Data Catalog |
| **Department of HIV and AIDS Document Management System** (`portal-dms-hiv-health-gov-mw`) | `datasets.search` | Check the license on each dataset before reuse. — Department of HIV and AIDS Document Management System |
| **Department of Industrial Works Data Catalog** (`portal-diw-dataset-diw-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department of Industrial Works Data Catalog |
| **Department of Intellectual Property Data Catalog** (`portal-catalog-ipthailand-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Department of Intellectual Property Data Catalog |
| **Department of Land Development Accounting System** (`portal-lddcatalog-ldd-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department of Land Development Accounting System |
| **Department of Land Transport Government Data Catalog** (`portal-gdcatalog-dlt-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department of Land Transport Government Data Catalog |
| **Department of Transportation Open Data Portal** (`portal-data-transportation-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Department of Transportation Open Data Portal |
| **Deposita Dados** (`portal-depositadados-ibict-br`) | `datasets.search` | Check the license on each dataset before reuse. — Deposita Dados |
| **depositar.io Open Data Portal** (`portal-data-depositar-io`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — depositar.io Open Data Portal |
| **Des données libresde la Métropole clermontoise** (`portal-opendata-clermontmetropole-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Des données libresde la Métropole clermontoise |
| **DetroitData** (`portal-detroitdata-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DetroitData |
| **DGEFP Opendatasoft Catalog** (`portal-dgefp-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DGEFP Opendatasoft Catalog |
| **Dharmasraya Regency Government Open Data Portal** (`portal-satudata-dharmasrayakab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Dharmasraya Regency Government Open Data Portal |
| **Digital Arctic Shipping Data Catalogue** (`portal-catalog-das-nersc-no`) | `datasets.search` | Check the license on each dataset before reuse. — Digital Arctic Shipping Data Catalogue |
| **Digital Wallonia Mobility in Liège Metropolis** (`portal-spi-digitalwallonia-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Digital Wallonia Mobility in Liège Metropolis |
| **Digital Wallonia Regional Connectivity Platform** (`portal-prc-digitalwallonia-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Digital Wallonia Regional Connectivity Platform |
| **Digital Wallonia Regional Connectivity Platform (d4w-digitalwallonia.opendatasoft.com)** (`portal-d4w-digitalwallonia-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Digital Wallonia Regional Connectivity Platform (d4w-digitalwallonia.opendatasoft.com) |
| **Digitization Knowledge** (`portal-digitizationknowledge-org`) | `datasets.search` | Check the license on each dataset before reuse. — Digitization Knowledge |
| **DIPC data repository** (`portal-dataverse-dipc-org`) | `datasets.search` | Check the license on each dataset before reuse. — DIPC data repository |
| **Diputación de Córdoba - Datos Abiertos** (`portal-dipucordoba-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Diputación de Córdoba - Datos Abiertos |
| **Diputación de Salamanca Datos** (`portal-datosabiertossalamanca-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Diputación de Salamanca Datos |
| **DITP Data Catalog** (`portal-datacatalog-ditp-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DITP Data Catalog |
| **DLA Open Data** (`portal-opendata-dla-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DLA Open Data |
| **DO101Mtl - gracieuseté de OpenDataSoft catalog** (`portal-do101mtl-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — DO101Mtl - gracieuseté de OpenDataSoft catalog |
| **Données d Issy-les-Moulineaux** (`portal-data-issy-com`) | `datasets.search` | Check the license on each dataset before reuse. — Données d Issy-les-Moulineaux |
| **Données ouvertes Hydro-Québec** (`portal-donnees-hydroquebec-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Données ouvertes Hydro-Québec |
| **Données Québec** (`portal-donneesquebec-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Données Québec |
| **Donostia.eus Datuirekiak** (`portal-www-donostia-eus`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Donostia.eus Datuirekiak |
| **Doubs** (`portal-opendata-doubs-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Doubs |
| **DR-NTU (Data)** (`portal-researchdata-ntu-edu-sg`) | `datasets.search` | Check the license on each dataset before reuse. — DR-NTU (Data) |
| **Duchenne Data Repository** (`portal-repository-duchennedatafoundation-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Duchenne Data Repository |
| **Dumfries Open Data Portal** (`portal-data-dumfriesva-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Dumfries Open Data Portal |
| **DUO Open Onderwijsdata** (`portal-onderwijsdata-duo-nl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — DUO Open Onderwijsdata |
| **Département de l'Aude Open data portal** (`portal-opendata-aude-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Département de l'Aude Open data portal |
| **Département de la Mayenne Open data portal** (`portal-data-lamayenne-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Département de la Mayenne Open data portal |
| **Dépôt de données ONICSE** (`portal-donnees-onicse-uqat-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Dépôt de données ONICSE |
| **E-REDES Open Data Portal** (`portal-e-redes-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — E-REDES Open Data Portal |
| **e-zy BW — Le portail Open Data du Brabant wallon** (`portal-www-e-zybw-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — e-zy BW — Le portail Open Data du Brabant wallon |
| **Eawag Open Data Portal** (`portal-opendata-eawag-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Eawag Open Data Portal |
| **EcoSIS Spectral Library** (`portal-data-ecosis-org`) | `datasets.search` | Check the license on each dataset before reuse. — EcoSIS Spectral Library |
| **Edmond** (`portal-edmond-mpg-de`) | `datasets.search` | Check the license on each dataset before reuse. — Edmond |
| **Educational data provision system operated by the Center for Mathematics and Data Science, Hokkaido University** (`portal-data-mdsc-hokudai-ac-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Educational data provision system operated by the Center for Mathematics and Data Science, Hokkaido University |
| **EEF Data Catalog** (`portal-catalog-eef-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — EEF Data Catalog |
| **EGAT Government Data Catalog** (`portal-gdcatalog-egat-co-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — EGAT Government Data Catalog |
| **EITB Open Data** (`portal-eitbaldea-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — EITB Open Data |
| **EKT Open Data Portal** (`portal-data-ekt-gr`) | `datasets.search` | Check the license on each dataset before reuse. — EKT Open Data Portal |
| **El Registro de Emisiones y Transferencias de Contaminantes (RETC)** (`portal-datosretc-mma-gob-cl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — El Registro de Emisiones y Transferencias de Contaminantes (RETC) |
| **Electronic Transactions Development Agency (ETDA), Thailand Open Data Portal** (`portal-opendata-etda-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — Electronic Transactions Development Agency (ETDA), Thailand Open Data Portal |
| **Elia Open Data Portal** (`portal-opendata-elia-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Elia Open Data Portal |
| **EMAC Open-Source CKAN Data Repository** (`portal-ckan-emac-gsfc-nasa-gov`) | `datasets.search` | Check the license on each dataset before reuse. — EMAC Open-Source CKAN Data Repository |
| **EMEL Data Platform** (`portal-dados-emel-pt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — EMEL Data Platform |
| **Encinitas Data & Insights** (`portal-datainsights-encinitasca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Encinitas Data & Insights |
| **Endeavour Energy Open Data** (`portal-data-endeavourenergy-com-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Endeavour Energy Open Data |
| **ENEA Casaccia Open Data** (`portal-ckan-casaccia-enea-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ENEA Casaccia Open Data |
| **ENERGY STAR Product Data Catalog** (`portal-data-energystar-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ENERGY STAR Product Data Catalog |
| **Entrepôt Recherche Data Gouv** (`portal-entrepot-recherche-data-gouv-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Entrepôt Recherche Data Gouv |
| **EnviDat** (`portal-www-envidat-ch`) | `datasets.search` | Check the license on each dataset before reuse. — EnviDat |
| **EPPO Data Catalog** (`portal-catalog-eppo-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — EPPO Data Catalog |
| **Espai de dades de l'ESS** (`portal-espaidedades-dadess-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Espai de dades de l'ESS |
| **ESTER project Dataverse** (`portal-dataverse-ester-project-org`) | `datasets.search` | Check the license on each dataset before reuse. — ESTER project Dataverse |
| **Etiolles** (`portal-etiolles-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Etiolles |
| **Eurobodalla Shire Council Open Data** (`portal-eurobodalla-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Eurobodalla Shire Council Open Data |
| **Everett Open Data Portal** (`portal-data-everettwa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Everett Open Data Portal |
| **Explore — data.seineouest.fr - Boulogne-Billancourt - Opendatasoft** (`portal-boulognebillancourt-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Explore — data.seineouest.fr - Boulogne-Billancourt - Opendatasoft |
| **Explore — OpenData Etiolles** (`portal-data-etiolles-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Explore — OpenData Etiolles |
| **Fair3R** (`portal-fair3r-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fair3R |
| **Fairfield City Council Data Portal** (`portal-data-fairfieldcity-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fairfield City Council Data Portal |
| **Falkland Islands Data Portal** (`portal-dataportal-saeri-org`) | `datasets.search` | Check the license on each dataset before reuse. — Falkland Islands Data Portal |
| **FAO Data Catalogue** (`portal-data-apps-fao-org`) | `datasets.search` | Check the license on each dataset before reuse. — FAO Data Catalogue |
| **Federal Aviation Administration Open Data Portal** (`portal-catalog-data-faa-gov`) | `datasets.search` | Check the license on each dataset before reuse. — Federal Aviation Administration Open Data Portal |
| **FGCU Research Data Repository** (`portal-dataverse-fgcu-edu`) | `datasets.search` | Check the license on each dataset before reuse. — FGCU Research Data Repository |
| **FGV Dataverse** (`portal-dataverse-fgv-br`) | `datasets.search` | Check the license on each dataset before reuse. — FGV Dataverse |
| **FID move** (`portal-data-fid-move-de`) | `datasets.search` | Check the license on each dataset before reuse. — FID move |
| **Finnish Ecosystem Observatory CKAN** (`portal-ckanfeo-ymparisto-fi`) | `datasets.search` | Check the license on each dataset before reuse. — Finnish Ecosystem Observatory CKAN |
| **Fiscal Focus Pittsburgh** (`portal-fiscalfocus-pittsburghpa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fiscal Focus Pittsburgh |
| **Florida International University Research Data Portal** (`portal-dataverse-fiu-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Florida International University Research Data Portal |
| **Fortaleza Dados Abertos** (`portal-dados-fortaleza-ce-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Fortaleza Dados Abertos |
| **Franklin Performance & Financial Reports** (`portal-performance-franklintn-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Franklin Performance & Financial Reports |
| **Fred @ Labs catalog** (`portal-fpassaniti-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Fred @ Labs catalog |
| **Freie Universität Berlin Scientific Data Repository** (`portal-planetary-data-portal-org`) | `datasets.search` | Check the license on each dataset before reuse. — Freie Universität Berlin Scientific Data Repository |
| **Fukuyama City Open Data Portal** (`portal-data-city-fukuyama-hiroshima-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fukuyama City Open Data Portal |
| **Fulton County Open Data** (`portal-sharefulton-fultoncountyga-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fulton County Open Data |
| **Fulton County, Georgia - Open Data** (`portal-data-fultoncountyga-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Fulton County, Georgia - Open Data |
| **Gaziantep Metropolitan Municipality's Open Data Portal** (`portal-acikveri-gaziantep-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Gaziantep Metropolitan Municipality's Open Data Portal |
| **Gender Data Lab Data Catalog** (`portal-data-genderdatalab-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Gender Data Lab Data Catalog |
| **Gent open data portaal** (`portal-data-stad-gent`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Gent open data portaal |
| **Geocatalogus Open Data Portal** (`portal-geocatalogus-nl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Geocatalogus Open Data Portal |
| **GeoMaster CKAN** (`portal-ckan-geomaster-pt`) | `datasets.search` | Check the license on each dataset before reuse. — GeoMaster CKAN |
| **George Mason University Dataverse** (`portal-dataverse-orc-gmu-edu`) | `datasets.search` | Check the license on each dataset before reuse. — George Mason University Dataverse |
| **Geospatial Center Data Hub** (`portal-data-gss-stonybrook-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Geospatial Center Data Hub |
| **GeoSphere Austria Data Hub** (`portal-data-hub-geosphere-at`) | `datasets.search` | Check the license on each dataset before reuse. — GeoSphere Austria Data Hub |
| **German Archaeological Institute Open Data Portal** (`portal-repo-dainst-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — German Archaeological Institute Open Data Portal |
| **Gerontomics** (`portal-gerontomics-aging-research-group`) | `datasets.search` | Check the license on each dataset before reuse. — Gerontomics |
| **GEUS dataverse** (`portal-dataverse-geus-dk`) | `datasets.search` | Check the license on each dataset before reuse. — GEUS dataverse |
| **Giant Mine Oversight Board Data Catalog** (`portal-data-gmob-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Giant Mine Oversight Board Data Catalog |
| **Gifu prefecture open data** (`portal-gifu-opendata-pref-gifu-lg-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Gifu prefecture open data |
| **Girona Open Data** (`portal-www-girona-cat`) | `datasets.search` | Check the license on each dataset before reuse. — Girona Open Data |
| **GISTDA Open Data** (`portal-opendata-gistda-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — GISTDA Open Data |
| **GNWT Open Data Portal** (`portal-opendata-gov-nt-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — GNWT Open Data Portal |
| **Government Data Catalog (GD Catalog)** (`portal-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Government Data Catalog (GD Catalog) |
| **Government of Alberta open datasets** (`portal-open-alberta-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Government of Alberta open datasets |
| **Government of Nova Scotia open data** (`portal-data-novascotia-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Government of Nova Scotia open data |
| **GPS - Grand Paris Sud Open data portal** (`portal-evrycourcouronnes-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — GPS - Grand Paris Sud Open data portal |
| **GPS - Grand Paris Sud Open data portal** (`portal-saintgermainlescorbeil-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — GPS - Grand Paris Sud Open data portal |
| **GPSO - Grand Paris Seine Ouest - OpenData catalog** (`portal-data-seineouest-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — GPSO - Grand Paris Seine Ouest - OpenData catalog |
| **Grand Paris Grand Est** (`portal-data-grandparisgrandest-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grand Paris Grand Est |
| **Grand Paris Seine et Oise Open Data** (`portal-gpseo-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grand Paris Seine et Oise Open Data |
| **Grand Paris Seine Ouest** (`portal-sevres-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grand Paris Seine Ouest |
| **Grand Paris Seine Ouest** (`portal-vanves-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grand Paris Seine Ouest |
| **Grand Paris Sud Open Data** (`portal-stpdp-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grand Paris Sud Open Data |
| **GRDF Open Data catalog** (`portal-opendata-grdf-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — GRDF Open Data catalog |
| **Greece National Data Portal** (`portal-data-gov-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Greece National Data Portal |
| **Greenpeace Datenportal** (`portal-daten-greenpeace-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Greenpeace Datenportal |
| **Grigny91 – Open Data catalog** (`portal-www-data-grigny91-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Grigny91 – Open Data catalog |
| **Groupe BPCE Open Data Portal** (`portal-bpce-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Groupe BPCE Open Data Portal |
| **GSQ Open Data Portal** (`portal-geoscience-data-qld-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — GSQ Open Data Portal |
| **Guide Orientation SPOT Martinique** (`portal-guideorientation-spot-mq`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Guide Orientation SPOT Martinique |
| **Guyane SIG catalog** (`portal-www-guyane-sig-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Guyane SIG catalog |
| **Górnośląsko-Zagłębiowska Metropolia open data portal** (`portal-otwartedane-metropoliagzm-pl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Górnośląsko-Zagłębiowska Metropolia open data portal |
| **H-Mat Open Data Portal** (`portal-data-h-mat-org`) | `datasets.search` | Check the license on each dataset before reuse. — H-Mat Open Data Portal |
| **Hai Phong City Open Data Portal** (`portal-data-haiphong-gov-vn`) | `datasets.search` | Check the license on each dataset before reuse. — Hai Phong City Open Data Portal |
| **Hakai Data Catalogue** (`portal-catalogue-hakai-org`) | `datasets.search` | Check the license on each dataset before reuse. — Hakai Data Catalogue |
| **HARDMIN-HELIX** (`portal-hardmin-heal-link-gr`) | `datasets.search` | Check the license on each dataset before reuse. — HARDMIN-HELIX |
| **Hawaii Campaign Spending Commission Data** (`portal-hicscdata-hawaii-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Hawaii Campaign Spending Commission Data |
| **Hawaii Department of Transportation Contracts Data Catalog** (`portal-hidot-contracts-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Hawaii Department of Transportation Contracts Data Catalog |
| **Hawaii Open Data** (`portal-opendata-hawaii-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Hawaii Open Data |
| **Hawkesbury City Council Open Data Portal** (`portal-data-hawkesbury-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Hawkesbury City Council Open Data Portal |
| **HCSDatos** (`portal-datos-cchs-csic-es`) | `datasets.search` | Check the license on each dataset before reuse. — HCSDatos |
| **Health Data Netherlands CKAN** (`portal-ckan-acc-healthdata-nl`) | `datasets.search` | Check the license on each dataset before reuse. — Health Data Netherlands CKAN |
| **Health Data NY** (`portal-health-data-ny-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Health Data NY |
| **HEF AgriHUB - Forschungsdaten Infrastruktur** (`portal-agrihub-gis-lrg-tum-de`) | `datasets.search` | Check the license on each dataset before reuse. — HEF AgriHUB - Forschungsdaten Infrastruktur |
| **HeiDATA** (`portal-heidata-uni-heidelberg-de`) | `datasets.search` | Check the license on each dataset before reuse. — HeiDATA |
| **HiDALGO2 CKAN** (`portal-ckan-hidalgo2-eu`) | `datasets.search` | Check the license on each dataset before reuse. — HiDALGO2 CKAN |
| **Himachal Pradesh data catalog** (`portal-ckan-himdataportal-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Himachal Pradesh data catalog |
| **Hokkaido Open Data Association open data portal** (`portal-ckan-hoda-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Hokkaido Open Data Association open data portal |
| **Hong Kong Open Data Portal** (`portal-data-gov-hk`) | `datasets.search` | Check the license on each dataset before reuse. — Hong Kong Open Data Portal |
| **Hong Kong Public Policy Database** (`portal-data-hkppdb-org`) | `datasets.search` | Check the license on each dataset before reuse. — Hong Kong Public Policy Database |
| **Honolulu County, Hi Open Data** (`portal-data-honolulu-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Honolulu County, Hi Open Data |
| **Houston - Texas Open Data Portal** (`portal-data-houstontx-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Houston - Texas Open Data Portal |
| **Howard County - Open Data Portal – Open Data Portal** (`portal-opendata-howardcountymd-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Howard County - Open Data Portal – Open Data Portal |
| **Hradec Králové open data (CKAN)** (`portal-ckan-mmhk-cz`) | `datasets.search` | Check the license on each dataset before reuse. — Hradec Králové open data (CKAN) |
| **HRDI Data Catalog** (`portal-hrdi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — HRDI Data Catalog |
| **HSRI Open Data** (`portal-opendata-hsri-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — HSRI Open Data |
| **Humanitarian Data Exchange (HDX)** (`portal-data-humdata-org`) | `datasets.search` | Check the license on each dataset before reuse. — Humanitarian Data Exchange (HDX) |
| **Hungarian Open Data Catalog** (`portal-opendata-hu`) | `datasets.search` | Check the license on each dataset before reuse. — Hungarian Open Data Catalog |
| **Hutan Harapan Lumbung Data** (`portal-dataset-lumbung-hutanharapan-id`) | `datasets.search` | Check the license on each dataset before reuse. — Hutan Harapan Lumbung Data |
| **Hérault Data catalog** (`portal-www-herault-data-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Hérault Data catalog |
| **IAEA Data Platform** (`portal-data-iaea-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — IAEA Data Platform |
| **IATI Registry** (`portal-iatiregistry-org`) | `datasets.search` | Check the license on each dataset before reuse. — IATI Registry |
| **IDE Gran Canaria Open Data** (`portal-opendata-idegrancanaria-es`) | `datasets.search` | Check the license on each dataset before reuse. — IDE Gran Canaria Open Data |
| **IDELIS catalog** (`portal-data-idelis-fr`) | `datasets.search` | Check the license on each dataset before reuse. — IDELIS catalog |
| **IFDC Dataverse** (`portal-dataverse-ifdc-org`) | `datasets.search` | Check the license on each dataset before reuse. — IFDC Dataverse |
| **IGS PAS Data Portal** (`portal-dataportal-ing-pan-pl`) | `datasets.search` | Check the license on each dataset before reuse. — IGS PAS Data Portal |
| **IHP Water Information Network System (IHP-WINS)** (`portal-ihp-wins-unesco-org`) | `datasets.search` | Check the license on each dataset before reuse. — IHP Water Information Network System (IHP-WINS) |
| **IITA Datasets** (`portal-data-iita-org`) | `datasets.search` | Check the license on each dataset before reuse. — IITA Datasets |
| **Impact STLCO** (`portal-impact-stlouisco-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Impact STLCO |
| **India Data Portal** (`portal-ckan-indiadataportal-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — India Data Portal |
| **Indiana Data Hub** (`portal-hub-mph-in-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Indiana Data Hub |
| **Indice dei domicili digitali della pubblica amministrazione e dei Gestori del pubblici servizi** (`portal-indicepa-gov-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Indice dei domicili digitali della pubblica amministrazione e dei Gestori del pubblici servizi |
| **InDoRES Biodiversity and Ecology Data** (`portal-data-indores-fr`) | `datasets.search` | Check the license on each dataset before reuse. — InDoRES Biodiversity and Ecology Data |
| **INESC TEC research data repository** (`portal-rdm-inesctec-pt`) | `datasets.search` | Check the license on each dataset before reuse. — INESC TEC research data repository |
| **Info Repositorio SEEDF** (`portal-inforepositorio-se-df-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Info Repositorio SEEDF |
| **info-financiere catalog** (`portal-info-financiere-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — info-financiere catalog |
| **Infogreffe (under oversight of French Ministry of Justice) Open data portal** (`portal-www-opendata-infogreffe-com`) | `datasets.search` | Check the license on each dataset before reuse. — Infogreffe (under oversight of French Ministry of Justice) Open data portal |
| **Infogreffe Open data portal** (`portal-opendata-datainfogreffe-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Infogreffe Open data portal |
| **Information Access | Nova Scotia** (`portal-openinformation-novascotia-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Information Access | Nova Scotia |
| **Information accounting system of the Mulberry Department** (`portal-catalog-qsds-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Information accounting system of the Mulberry Department |
| **Information not directly available in source or search results. Open data portal** (`portal-data-agriculturelittorale-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Information not directly available in source or search results. Open data portal |
| **Infrabel - Open Data** (`portal-opendata-infrabel-be`) | `datasets.search` | Check the license on each dataset before reuse. — Infrabel - Open Data |
| **INGENIUM Open Data and Open Science Repository** (`portal-opendata-ingenium-university-eu`) | `datasets.search` | Check the license on each dataset before reuse. — INGENIUM Open Data and Open Science Repository |
| **inistry of Tourism and Sports data catalog (Thailand)** (`portal-ckan-mots-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — inistry of Tourism and Sports data catalog (Thailand) |
| **INPTDAT The Data Platform for Plasma Technology** (`portal-www-inptdat-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — INPTDAT The Data Platform for Plasma Technology |
| **Institute of Russian Literature Dataverse** (`portal-dataverse-pushdom-ru`) | `datasets.search` | Check the license on each dataset before reuse. — Institute of Russian Literature Dataverse |
| **Internationa year of Salmon Data catalogue** (`portal-data-npafc-org`) | `datasets.search` | Check the license on each dataset before reuse. — Internationa year of Salmon Data catalogue |
| **International Network for Terrestrial Research and Monitoring in the Arctic Data Portal** (`portal-dataportal-eu-interact-org`) | `datasets.search` | Check the license on each dataset before reuse. — International Network for Terrestrial Research and Monitoring in the Arctic Data Portal |
| **INU Bigdata Bridge Portal** (`portal-bridge-inu-ac-kr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — INU Bigdata Bridge Portal |
| **ioerDATA** (`portal-data-fdz-ioer-de`) | `datasets.search` | Check the license on each dataset before reuse. — ioerDATA |
| **IOOS Catalog** (`portal-data-ioos-us`) | `datasets.search` | Check the license on each dataset before reuse. — IOOS Catalog |
| **IoT Lab CKAN** (`portal-ckan-iotlab-com`) | `datasets.search` | Check the license on each dataset before reuse. — IoT Lab CKAN |
| **IRD Data Catalog** (`portal-dataverse-ird-fr`) | `datasets.search` | Check the license on each dataset before reuse. — IRD Data Catalog |
| **Irish Public Service Data Catalogue** (`portal-datacatalogue-gov-ie`) | `datasets.search` | Check the license on each dataset before reuse. — Irish Public Service Data Catalogue |
| **ISAE-SUPAERO Dataverse** (`portal-dataverse-isae-supaero-fr`) | `datasets.search` | Check the license on each dataset before reuse. — ISAE-SUPAERO Dataverse |
| **Israel Government Open Data Portal** (`portal-data-gov-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Israel Government Open Data Portal |
| **ISSDA Dataverse** (`portal-issda-ucd-ie`) | `datasets.search` | Check the license on each dataset before reuse. — ISSDA Dataverse |
| **ISTAKA - Inhil Satu Data Medeka** (`portal-data-inhilkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ISTAKA - Inhil Satu Data Medeka |
| **ItaliaMeteo Open Data Catalog** (`portal-mistral-cat-hpc-cineca-it`) | `datasets.search` | Check the license on each dataset before reuse. — ItaliaMeteo Open Data Catalog |
| **Italian Institute of Technology (IIT)** (`portal-dataverse-iit-it`) | `datasets.search` | Check the license on each dataset before reuse. — Italian Institute of Technology (IIT) |
| **İzmir Büyükşehir Belediyesi Açık Veri Portalı** (`portal-acikveri-bizizmir-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — İzmir Büyükşehir Belediyesi Açık Veri Portalı |
| **Jaljulia Open Data Portal** (`portal-jaljulia-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Jaljulia Open Data Portal |
| **Japan e-gov data portal** (`portal-data-e-gov-go-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Japan e-gov data portal |
| **Japan Geospatial Information Center** (`portal-www-geospatial-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Japan Geospatial Information Center |
| **Jawa Tengah Open data** (`portal-data-jatengprov-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Jawa Tengah Open data |
| **Jersey city open data** (`portal-data-jerseycitynj-gov`) | `datasets.search` | Check the license on each dataset before reuse. — Jersey city open data |
| **Jerusalem Open Data Portal** (`portal-jerusalem-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Jerusalem Open Data Portal |
| **Jig group open data platform** (`portal-ckan-odp-jig-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Jig group open data platform |
| **Johns Creek Police Department** (`portal-policeview-johnscreekga-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Johns Creek Police Department |
| **Journal Officiel** (`portal-www-journal-officiel-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Journal Officiel |
| **Journal officiel data DILA** (`portal-journal-officiel-datadila-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Journal officiel data DILA |
| **JPL Open Repository** (`portal-dataverse-jpl-nasa-gov`) | `datasets.search` | Check the license on each dataset before reuse. — JPL Open Repository |
| **Justice Hub Legal & Justice Data** (`portal-justicehub-in`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Justice Hub Legal & Justice Data |
| **Jülich DATA** (`portal-data-fz-juelich-de`) | `datasets.search` | Check the license on each dataset before reuse. — Jülich DATA |
| **Kabupaten Bolaang Mongondow Open Data** (`portal-opendata-bolmongkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Kabupaten Bolaang Mongondow Open Data |
| **Kabupaten Kepahiang Open Data** (`portal-data-kepahiangkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Kabupaten Kepahiang Open Data |
| **Kabupaten Kutai Barat Open Data** (`portal-data-kutaibaratkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Kabupaten Kutai Barat Open Data |
| **Kabupaten Parigi Moutong Open Data** (`portal-data-parigimoutongkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kabupaten Parigi Moutong Open Data |
| **Kabupaten Rembang Open Data** (`portal-data-rembangkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kabupaten Rembang Open Data |
| **Kabupaten Serang Open Data** (`portal-opendata-serangkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Kabupaten Serang Open Data |
| **Kabupaten Wonosobo Open Data** (`portal-opendata-wonosobokab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Kabupaten Wonosobo Open Data |
| **Kaduna State Open Data Portal** (`portal-ckan-kdbs-ng`) | `datasets.search` | Check the license on each dataset before reuse. — Kaduna State Open Data Portal |
| **Kadıköy Belediyesi open data portal** (`portal-acikveri-kadikoy-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kadıköy Belediyesi open data portal |
| **Kalamazoo Open Data** (`portal-data-kalamazoocity-org`) | `datasets.search` | Check the license on each dataset before reuse. — Kalamazoo Open Data |
| **Kalasin Provincial Open Data Portal** (`portal-kalasin-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Kalasin Provincial Open Data Portal |
| **Kamphaeng Phet Provincial Open Data Portal** (`portal-kamphaengphet-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kamphaeng Phet Provincial Open Data Portal |
| **Kanagawa Prefecture Open Data Catalog** (`portal-catalog-opendata-pref-kanagawa-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kanagawa Prefecture Open Data Catalog |
| **Kanazawa City Open Data Portal** (`portal-catalog-data-city-kanazawa-ishikawa-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kanazawa City Open Data Portal |
| **Kanchanaburi Provincial Open Data Portal** (`portal-kanchanaburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kanchanaburi Provincial Open Data Portal |
| **KAPSARC Data Portal** (`portal-datasource-kapsarc-org`) | `datasets.search` | Check the license on each dataset before reuse. — KAPSARC Data Portal |
| **KaruData** (`portal-www-karudata-com`) | `datasets.search` | Check the license on each dataset before reuse. — KaruData |
| **KaruData - Opendatasoft - Guadeloupe** (`portal-regionguadeloupe-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — KaruData - Opendatasoft - Guadeloupe |
| **Katalogdata Cilegon** (`portal-katalogdata-cilegon-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Katalogdata Cilegon |
| **Katrineholms geodata** (`portal-geodata-katrineholm-se`) | `datasets.search` | Check the license on each dataset before reuse. — Katrineholms geodata |
| **KEEN Data Management Platform** (`portal-infraverse-zih-tu-dresden-de`) | `datasets.search` | Check the license on each dataset before reuse. — KEEN Data Management Platform |
| **Kfar Saba Open Data Portal** (`portal-kfar-saba-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kfar Saba Open Data Portal |
| **Khon Kaen Provincial Open Data Portal** (`portal-khonkaen-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Khon Kaen Provincial Open Data Portal |
| **King County Open Data** (`portal-data-kingcounty-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — King County Open Data |
| **KISTI-BUU CKAN Platform** (`portal-aida-informatics-buu-ac-th`) | `datasets.search` | Check the license on each dataset before reuse. — KISTI-BUU CKAN Platform |
| **KlimaKonform** (`portal-klimakonform-dmp-geo-tu-dresden-de`) | `datasets.search` | Check the license on each dataset before reuse. — KlimaKonform |
| **KM3NeT Open Data** (`portal-opendata-km3net-de`) | `datasets.search` | Check the license on each dataset before reuse. — KM3NeT Open Data |
| **KNMI Data Platform** (`portal-dataplatform-knmi-nl`) | `datasets.search` | Check the license on each dataset before reuse. — KNMI Data Platform |
| **Kobe City Open Data Catalog** (`portal-catalog-city-kobe-lg-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kobe City Open Data Catalog |
| **Konya Metropolitan Municipality open data portal** (`portal-acikveri-konya-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Konya Metropolitan Municipality open data portal |
| **Kota Salatiga Open Data** (`portal-data-salatiga-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Kota Salatiga Open Data |
| **Krabi Provincial Open Data Portal** (`portal-krabi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Krabi Provincial Open Data Portal |
| **KU Leuven RDR** (`portal-rdr-kuleuven-be`) | `datasets.search` | Check the license on each dataset before reuse. — KU Leuven RDR |
| **KümeData** (`portal-kumedata-ulagos-cl`) | `datasets.search` | Check the license on each dataset before reuse. — KümeData |
| **Kütahya Belediyesi Açık Veri Platformu** (`portal-acikveri-kutahya-bel-tr`) | `datasets.search` | Check the license on each dataset before reuse. — Kütahya Belediyesi Açık Veri Platformu |
| **L'Open data de la Ville de Vincennes catalog** (`portal-data-vincennes-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — L'Open data de la Ville de Vincennes catalog |
| **La plateforme open data de la Région Île-de-France** (`portal-data-iledefrance-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — La plateforme open data de la Région Île-de-France |
| **La plateforme open data de la Région Île-de-France** (`portal-opendata-iledefrance-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — La plateforme open data de la Région Île-de-France |
| **La Universidad de Granada Open Data Portal** (`portal-opendata-ugr-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — La Universidad de Granada Open Data Portal |
| **LabUrbano Bogotá — Redes de Valor** (`portal-redesdevalor-bogota-laburbano-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — LabUrbano Bogotá — Redes de Valor |
| **Laimburg Data Catalog** (`portal-ladamas-laimburg-it`) | `datasets.search` | Check the license on each dataset before reuse. — Laimburg Data Catalog |
| **Lake Erie Dataverse** (`portal-dataverse-lakeeriedata-org`) | `datasets.search` | Check the license on each dataset before reuse. — Lake Erie Dataverse |
| **Lake Macquarie City Council Open Data Portal** (`portal-data-lakemac-com-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lake Macquarie City Council Open Data Portal |
| **LaMMA CKAN** (`portal-dati-lamma-toscana-it`) | `datasets.search` | Check the license on each dataset before reuse. — LaMMA CKAN |
| **Lampang Local Government Open Data Portal** (`portal-lampang-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lampang Local Government Open Data Portal |
| **Lampang Provincial Open Data Portal** (`portal-lampang-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lampang Provincial Open Data Portal |
| **Lamphun Local Government Open Data Portal** (`portal-lamphun-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lamphun Local Government Open Data Portal |
| **Lamphun Provincial Open Data Portal** (`portal-lamphun-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lamphun Provincial Open Data Portal |
| **Landesregierung Nordrhein-Westfalen Open Data Portal** (`portal-open-nrw`) | `datasets.search` | Check the license on each dataset before reuse. — Landesregierung Nordrhein-Westfalen Open Data Portal |
| **LattesData** (`portal-lattesdata-cnpq-br`) | `datasets.search` | Check the license on each dataset before reuse. — LattesData |
| **Latvijas Atvērto datu portāls** (`portal-data-gov-lv`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Latvijas Atvērto datu portāls |
| **LED Open Data** (`portal-opendata-led-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — LED Open Data |
| **Lehman College Community Connect: Bronx Information Portal – Bronx Information Portal – Lehman College** (`portal-bronx-lehman-cuny-edu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lehman College Community Connect: Bronx Information Portal – Bronx Information Portal – Lehman College |
| **Leibniz University Hannover Data Catalog** (`portal-data-uni-hannover-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Leibniz University Hannover Data Catalog |
| **Leicester Open Data** (`portal-data-leicester-gov-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Leicester Open Data |
| **LibraData (University of Virginia Dataverse)** (`portal-dataverse-lib-virginia-edu`) | `datasets.search` | Check the license on each dataset before reuse. — LibraData (University of Virginia Dataverse) |
| **Libya Open Data Portal** (`portal-opendata-gia-gov-ly`) | `datasets.search` | Check the license on each dataset before reuse. — Libya Open Data Portal |
| **Lieusaint** (`portal-lieusaint-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lieusaint |
| **lieusaint catalog** (`portal-data-ville-lieusaint-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — lieusaint catalog |
| **Liityntäkatalogi (Suomi.fi Integration Catalogue)** (`portal-liityntakatalogi-suomi-fi`) | `datasets.search` | Check the license on each dataset before reuse. — Liityntäkatalogi (Suomi.fi Integration Catalogue) |
| **Lingnan Data Repository** (`portal-dataverse-ln-edu-hk`) | `datasets.search` | Check the license on each dataset before reuse. — Lingnan Data Repository |
| **Lisses Grand Paris Sud** (`portal-lisses-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Lisses Grand Paris Sud |
| **LIST Open Repository (LORE)** (`portal-lore-list-lu`) | `datasets.search` | Check the license on each dataset before reuse. — LIST Open Repository (LORE) |
| **Lithuanian Data Archive for Social Sciences and Humanities (LiDA)** (`portal-lida-dataverse-lt`) | `datasets.search` | Check the license on each dataset before reuse. — Lithuanian Data Archive for Social Sciences and Humanities (LiDA) |
| **Liverpool City Council IoT & Open Data Platform** (`portal-data-liverpool-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Liverpool City Council IoT & Open Data Platform |
| **Liverpool Digital Commons** (`portal-lcrdigitalcommons-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Liverpool Digital Commons |
| **LMT Dataverse** (`portal-dp-lmtgtm-org`) | `datasets.search` | Check the license on each dataset before reuse. — LMT Dataverse |
| **LNB Datu portāls** (`portal-dati-lnb-lv`) | `datasets.search` | Check the license on each dataset before reuse. — LNB Datu portāls |
| **LOC Open Data Portal** (`portal-data-orcities-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — LOC Open Data Portal |
| **Local Government of Agglo Larochelle Open data portal** (`portal-d4c-agglo-larochelle-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Local Government of Agglo Larochelle Open data portal |
| **Local Government of Eurelien Open data portal** (`portal-data-eurelien-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Local Government of Eurelien Open data portal |
| **Local Government of Mairie Ris Orangis Open data portal** (`portal-data-mairie-ris-orangis-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Local Government of Mairie Ris Orangis Open data portal |
| **Local Government of Sarthe Open data portal** (`portal-data-sarthe-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Local Government of Sarthe Open data portal |
| **Local Government of Smartidf Open data portal** (`portal-data-smartidf-services`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Local Government of Smartidf Open data portal |
| **Loei Provincial Open Data Portal** (`portal-loei-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Loei Provincial Open Data Portal |
| **Logroño SmartCity Open Data** (`portal-opendata-logrono-es`) | `datasets.search` | Check the license on each dataset before reuse. — Logroño SmartCity Open Data |
| **Loire Atlantique Ouverture des Donnees (LOAD)** (`portal-data-loire-atlantique-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Loire Atlantique Ouverture des Donnees (LOAD) |
| **Lop Buri Provincial Open Data Portal** (`portal-lopburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Lop Buri Provincial Open Data Portal |
| **Los Angeles Open Data** (`portal-data-lacity-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Los Angeles Open Data |
| **Los Angeles Open Data - Controller Data** (`portal-controllerdata-lacity-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Los Angeles Open Data - Controller Data |
| **Ma'ale Adumim Open Data Portal** (`portal-maale-adummim-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ma'ale Adumim Open Data Portal |
| **MAC Sustainability | Sustainability - Metro Airports** (`portal-metroairports-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MAC Sustainability | Sustainability - Metro Airports |
| **Machida Open Data portal** (`portal-opendata-city-machida-tokyo-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Machida Open Data portal |
| **MACMA Metadata Catalog** (`portal-metadata-macmatlas-net`) | `datasets.search` | Check the license on each dataset before reuse. — MACMA Metadata Catalog |
| **Macoupin Open Data Portal – Open Data – Macoupin County** (`portal-data-macoupincountyil-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Macoupin Open Data Portal – Open Data – Macoupin County |
| **Macromolecular Xtallography – Raw Data Repository (MX-RDR)** (`portal-mxrdr-icm-edu-pl`) | `datasets.search` | Check the license on each dataset before reuse. — Macromolecular Xtallography – Raw Data Repository (MX-RDR) |
| **MaDiPHS Knowledge Library** (`portal-ckan-madiphs-org`) | `datasets.search` | Check the license on each dataset before reuse. — MaDiPHS Knowledge Library |
| **Mae Hong Son Provincial Open Data Portal** (`portal-maehongson-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mae Hong Son Provincial Open Data Portal |
| **Maha Sarakham Provincial Open Data Portal** (`portal-mahasarakham-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Maha Sarakham Provincial Open Data Portal |
| **Maitland open data catalog** (`portal-data-maitland-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Maitland open data catalog |
| **Makerere University Data Platform** (`portal-makerere-university-ai4d-hub-emergentai-ug`) | `datasets.search` | Check the license on each dataset before reuse. — Makerere University Data Platform |
| **Manaaki Whenua - Landcare Research DataStore** (`portal-datastore-landcareresearch-co-nz`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Manaaki Whenua - Landcare Research DataStore |
| **Mannheim Open Data** (`portal-mannheim-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mannheim Open Data |
| **MapAction Maps and data** (`portal-maps-mapaction-org`) | `datasets.search` | Check the license on each dataset before reuse. — MapAction Maps and data |
| **MapBiomas Data** (`portal-data-mapbiomas-org`) | `datasets.search` | Check the license on each dataset before reuse. — MapBiomas Data |
| **Marcus Institute Data Archive** (`portal-midas-hsl-harvard-edu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Marcus Institute Data Archive |
| **Marmaris Açık Veri Platformu** (`portal-acikveri-marmaris-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Marmaris Açık Veri Platformu |
| **Massachusetts Education-to-Career Research and Data Hub** (`portal-educationtocareer-data-mass-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Massachusetts Education-to-Career Research and Data Hub |
| **MATHSO SZE Data Repository** (`portal-datarepo-mathso-srv-sze-hu`) | `datasets.search` | Check the license on each dataset before reuse. — MATHSO SZE Data Repository |
| **MBA Data Catalogue** (`portal-ckan-mba-ac-uk`) | `datasets.search` | Check the license on each dataset before reuse. — MBA Data Catalogue |
| **MBLWHOI Library Dataverse** (`portal-dataverse-whoi-edu`) | `datasets.search` | Check the license on each dataset before reuse. — MBLWHOI Library Dataverse |
| **MEA Open Data** (`portal-opendata-mea-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — MEA Open Data |
| **Medical AI Data Sharing Platform** (`portal-data-mait-ai-in-th`) | `datasets.search` | Check the license on each dataset before reuse. — Medical AI Data Sharing Platform |
| **Meghalaya Data Portal** (`portal-ckan-meghalayadataportal-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Meghalaya Data Portal |
| **Mekong Delta Data Center Open Data** (`portal-opendata-mkdc-vn`) | `datasets.search` | Check the license on each dataset before reuse. — Mekong Delta Data Center Open Data |
| **MELDATA (ICARDA Dataverse)** (`portal-data-mel-cgiar-org`) | `datasets.search` | Check the license on each dataset before reuse. — MELDATA (ICARDA Dataverse) |
| **Mental Health Data Portal** (`portal-mental-data-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mental Health Data Portal |
| **Mesquite Texas Open Data Portal** (`portal-opendata-cityofmesquite-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mesquite Texas Open Data Portal |
| **Metro Ideas Data** (`portal-data-metroideas-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Metro Ideas Data |
| **Meudon** (`portal-meudon-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Meudon |
| **MHRI Dataverse** (`portal-mhridataverse-medstar-net`) | `datasets.search` | Check the license on each dataset before reuse. — MHRI Dataverse |
| **MI School Data Open Data Portal** (`portal-mischooldata-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MI School Data Open Data Portal |
| **MI Transparency - State Expenditures** (`portal-transparencyarchive-michigan-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MI Transparency - State Expenditures |
| **MICommunity Financial Dashboard** (`portal-mi-treasury-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MICommunity Financial Dashboard |
| **Minato City Open Data Portal** (`portal-opendata-city-minato-tokyo-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Minato City Open Data Portal |
| **Ministere de l'Agriculture** (`portal-e-agre-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ministere de l'Agriculture |
| **MINISTERE DE L'EDUCATION NATIONALE Open data portal** (`portal-grand-est-dataeducation-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MINISTERE DE L'EDUCATION NATIONALE Open data portal |
| **MINISTERE DE L’AGRICULTURE, DE L’AGROALIMENTAIRE ET DE LA FORÊT** (`portal-dgal-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MINISTERE DE L’AGRICULTURE, DE L’AGROALIMENTAIRE ET DE LA FORÊT |
| **Ministerio de las Culturas, las Artes y los Saberes** (`portal-investigacionartes-mincultura-gov-co`) | `datasets.search` | Check the license on each dataset before reuse. — Ministerio de las Culturas, las Artes y los Saberes |
| **Ministry of Culture Government Data Catalog** (`portal-gdcatalog-m-culture-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Ministry of Culture Government Data Catalog |
| **Ministère de l'Agriculture - Bureau de l'Ingénierie Applicative** (`portal-enseignement-agricole-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ministère de l'Agriculture - Bureau de l'Ingénierie Applicative |
| **Ministère des Affaires Sociales et de la Santé** (`portal-sports-sgsocialgouv-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ministère des Affaires Sociales et de la Santé |
| **Ministério da Infraestrutura: Bem vindo** (`portal-dados-transportes-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Ministério da Infraestrutura: Bem vindo |
| **Mississippi Medical Cannabis Program Data Portal** (`portal-data-mmcp-ms-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mississippi Medical Cannabis Program Data Portal |
| **Miyazaki Prefecture Data Catalog** (`portal-data-stat-pref-miyazaki-lg-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Miyazaki Prefecture Data Catalog |
| **Miyazaki Prefecture Disaster Prevention Clearing House** (`portal-ckan-pref-miyazaki-lg-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Miyazaki Prefecture Disaster Prevention Clearing House |
| **mldata.opendata.ai: The Provenance Sandbox** (`portal-mldata-opendata-ai`) | `datasets.search` | Check the license on each dataset before reuse. — mldata.opendata.ai: The Provenance Sandbox |
| **MobiData BW®** (`portal-mobidata-bw-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — MobiData BW® |
| **Modesto City View** (`portal-data-modestogov-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Modesto City View |
| **Moissy-Cramayel: Explore — OpenData** (`portal-data-moissy-cramayel-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Moissy-Cramayel: Explore — OpenData |
| **Montgomery County Public Schools data catalog** (`portal-data-montgomeryschoolsmd-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Montgomery County Public Schools data catalog |
| **Montgomery County, Md Open Data** (`portal-data-montgomerycountymd-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Montgomery County, Md Open Data |
| **Montreuil Data catalog** (`portal-data-montreuil-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Montreuil Data catalog |
| **Morrisville Open Data** (`portal-opendata-morrisvillenc-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Morrisville Open Data |
| **Morrisville Open Data** (`portal-opendata-townofmorrisville-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Morrisville Open Data |
| **MPCDF Metadata** (`portal-metastore-mpcdf-mpg-de`) | `datasets.search` | Check the license on each dataset before reuse. — MPCDF Metadata |
| **MRN Daten** (`portal-daten-digitale-mrn-de`) | `datasets.search` | Check the license on each dataset before reuse. — MRN Daten |
| **MSP Knowledge Catalogue** (`portal-catalogue-tools4msp-eu`) | `datasets.search` | Check the license on each dataset before reuse. — MSP Knowledge Catalogue |
| **MUEG Data Catalog** (`portal-data-eg-mahidol-ac-th`) | `datasets.search` | Check the license on each dataset before reuse. — MUEG Data Catalog |
| **Mukdahan Provincial Open Data Portal** (`portal-mukdahan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mukdahan Provincial Open Data Portal |
| **Mulhouse Alsace Agglomération — m2A Open Data** (`portal-data-mulhouse-alsace-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Mulhouse Alsace Agglomération — m2A Open Data |
| **Municipality of Malevizi Open Data** (`portal-data-malevizi-gov-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Municipality of Malevizi Open Data |
| **My Child Matters - Opendatasoft** (`portal-foundation-s-mychildmatters-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — My Child Matters - Opendatasoft |
| **Métropole Rouen Normandie Open data portal** (`portal-data-metropole-rouen-normandie-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Métropole Rouen Normandie Open data portal |
| **Nakhon Nayok Provincial Open Data Portal** (`portal-nakhonnayok-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nakhon Nayok Provincial Open Data Portal |
| **Nakhon Pathom Provincial Open Data Portal** (`portal-nakhonpathom-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nakhon Pathom Provincial Open Data Portal |
| **Nakhon Phanom Provincial Open Data Portal** (`portal-nakhonphanom-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nakhon Phanom Provincial Open Data Portal |
| **Nakhon Ratchasima Local Government Open Data Portal** (`portal-nakhonratchasima-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Nakhon Ratchasima Local Government Open Data Portal |
| **Nakhon Ratchasima Provincial Open Data Portal** (`portal-nakhonratchasima-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Nakhon Ratchasima Provincial Open Data Portal |
| **Nakhon Sawan Local Government Open Data Portal** (`portal-nakhonsawan-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Nakhon Sawan Local Government Open Data Portal |
| **Nakhon Sawan Provincial Open Data Portal** (`portal-nakhonsawan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nakhon Sawan Provincial Open Data Portal |
| **Nakhon Si Thammarat Provincial Open Data Portal** (`portal-nakhonsithammarat-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nakhon Si Thammarat Provincial Open Data Portal |
| **Namur Open Data Portal** (`portal-data-namur-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Namur Open Data Portal |
| **Nan Local Government Open Data Portal** (`portal-nan-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Nan Local Government Open Data Portal |
| **Nan Provincial Open Data Portal** (`portal-nan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nan Provincial Open Data Portal |
| **Nandy - Grand Paris Sud Opendata** (`portal-nandy-grandparissud-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Nandy - Grand Paris Sud Opendata |
| **Nantou County Government open data** (`portal-data-nantou-gov-tw`) | `datasets.search` | Check the license on each dataset before reuse. — Nantou County Government open data |
| **Napa County HHSA Open Data Portal** (`portal-data-napacounty-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Napa County HHSA Open Data Portal |
| **Narathiwat Provincial Open Data Portal** (`portal-narathiwat-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Narathiwat Provincial Open Data Portal |
| **Naresuan University Open Data** (`portal-opendata-nu-ac-th`) | `datasets.search` | Check the license on each dataset before reuse. — Naresuan University Open Data |
| **NASA Harvest Portal Data Catalog** (`portal-data-harvestportal-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NASA Harvest Portal Data Catalog |
| **NatCap Data Hub** (`portal-data-naturalcapitalalliance-stanford-edu`) | `datasets.search` | Check the license on each dataset before reuse. — NatCap Data Hub |
| **National Astronomical Research Institute data catalog** (`portal-data-narit-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — National Astronomical Research Institute data catalog |
| **National Center for High-Performance Computing (NCHC) Open Data Portal** (`portal-scidm-nchc-org-tw`) | `datasets.search` | Check the license on each dataset before reuse. — National Center for High-Performance Computing (NCHC) Open Data Portal |
| **National Cycling Data Exchange** (`portal-national-cycling-data-exchange-ncdap-org`) | `datasets.search` | Check the license on each dataset before reuse. — National Cycling Data Exchange |
| **National Geographic Institute Open data portal** (`portal-transportdata-be`) | `datasets.search` | Check the license on each dataset before reuse. — National Geographic Institute Open data portal |
| **National Grid Electricity Distribution Connected Data Portal** (`portal-connecteddata-nationalgrid-co-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National Grid Electricity Distribution Connected Data Portal |
| **National Health Data Catalogue** (`portal-ckan-healthdata-nl`) | `datasets.search` | Check the license on each dataset before reuse. — National Health Data Catalogue |
| **National history museum. Data Portal** (`portal-data-nhm-ac-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National history museum. Data Portal |
| **National Housing Authority data portal** (`portal-gdcatalog-nha-co-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National Housing Authority data portal |
| **National Housing Data Exchange** (`portal-housing-data-exchange-ahdap-org`) | `datasets.search` | Check the license on each dataset before reuse. — National Housing Data Exchange |
| **National Institute for Health Research** (`portal-nihr-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National Institute for Health Research |
| **National Library of Medicine – National Institutes of Health – Open Data Portal** (`portal-datadiscovery-nlm-nih-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National Library of Medicine – National Institutes of Health – Open Data Portal |
| **National Water Data Portal** (`portal-nwdp-nwic-gov-in`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — National Water Data Portal |
| **NATWORK Data Portal** (`portal-natwork-data-portal-iti-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NATWORK Data Portal |
| **NC Budget Management Open Data Portal** (`portal-linc-osbm-nc-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NC Budget Management Open Data Portal |
| **NC PFAS Research Network Catalog** (`portal-catalog-research-ncpfasnetwork-com`) | `datasets.search` | Check the license on each dataset before reuse. — NC PFAS Research Network Catalog |
| **NCHU Open AI Model and Dataset Platform** (`portal-aidata-nchu-edu-tw`) | `datasets.search` | Check the license on each dataset before reuse. — NCHU Open AI Model and Dataset Platform |
| **NCKU Open Data Platform** (`portal-data-ncku-edu-tw`) | `datasets.search` | Check the license on each dataset before reuse. — NCKU Open Data Platform |
| **Nebraska Department of Transportation Open Data** (`portal-ndotdata-nebraska-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nebraska Department of Transportation Open Data |
| **NECTEC Data Catalog** (`portal-opend-portal-nectec-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NECTEC Data Catalog |
| **NEOLAiA Open Data Repository** (`portal-data-neolaiacampus-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NEOLAiA Open Data Repository |
| **NESO Data Portal** (`portal-api-neso-energy`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NESO Data Portal |
| **Netanya Open Data Portal** (`portal-netanya-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Netanya Open Data Portal |
| **NETL EDX (Energy Data Exchange)** (`portal-edx-netl-doe-gov`) | `datasets.search` | Check the license on each dataset before reuse. — NETL EDX (Energy Data Exchange) |
| **Nevada Open Finance** (`portal-nvof-open-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nevada Open Finance |
| **New Jersey State Health Assessment Data (NJSHAD) - NJ.gov** (`portal-healthdata-nj-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — New Jersey State Health Assessment Data (NJSHAD) - NJ.gov |
| **New Mexico Water Data Initiative Open Data Portal** (`portal-catalog-newmexicowaterdata-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — New Mexico Water Data Initiative Open Data Portal |
| **New Orleans, La Open Data** (`portal-data-nola-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — New Orleans, La Open Data |
| **New York Open Data** (`portal-data-ny-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — New York Open Data |
| **New Zealand's Biological Heritage Data Repository** (`portal-data-bioheritage-nz`) | `datasets.search` | Check the license on each dataset before reuse. — New Zealand's Biological Heritage Data Repository |
| **NFDI Repo (Fraunhofer FOKUS)** (`portal-nfdirepo-fokus-fraunhofer-de`) | `datasets.search` | Check the license on each dataset before reuse. — NFDI Repo (Fraunhofer FOKUS) |
| **NHIT Data Fusion Center®** (`portal-fusioncenter-nhit-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NHIT Data Fusion Center® |
| **NHS Business Services Authority’s (NHSBSA) Open Data Portal** (`portal-opendata-nhsbsa-net`) | `datasets.search` | Check the license on each dataset before reuse. — NHS Business Services Authority’s (NHSBSA) Open Data Portal |
| **NIA National Innovation Agency's open data (Thailand)** (`portal-opendata-nia-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NIA National Innovation Agency's open data (Thailand) |
| **NIE Data Repository** (`portal-researchdata-nie-edu-sg`) | `datasets.search` | Check the license on each dataset before reuse. — NIE Data Repository |
| **NIE Networks Open Data Hub** (`portal-nienetworks-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — NIE Networks Open Data Hub |
| **Nikaia-Agios Ioannis Rentis Open Data Portal** (`portal-opendata-nikaia-rentis-gov-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nikaia-Agios Ioannis Rentis Open Data Portal |
| **NIOZ Data Repository** (`portal-doi-nioz-nl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NIOZ Data Repository |
| **NIRD Research Data Archive** (`portal-data-archive-sigma2-no`) | `datasets.search` | Check the license on each dataset before reuse. — NIRD Research Data Archive |
| **Nishiawakura Village Data Catalog** (`portal-ckan-nishiawakura-mulabo-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nishiawakura Village Data Catalog |
| **NJOIT Open Data Center** (`portal-data-nj-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NJOIT Open Data Center |
| **No extraction performed** (`portal-rec-stif-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — No extraction performed |
| **No information available from provided search results for URL opendata.kaaw.de** (`portal-opendata-kaaw-de`) | `datasets.search` | Check the license on each dataset before reuse. — No information available from provided search results for URL opendata.kaaw.de |
| **Nong Bua Lam Phu Local Government Open Data Portal** (`portal-nongbualamphu-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nong Bua Lam Phu Local Government Open Data Portal |
| **Nong Bua Lam Phu Provincial Open Data Portal** (`portal-nongbualamphu-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nong Bua Lam Phu Provincial Open Data Portal |
| **Nong Khai Provincial Open Data Portal** (`portal-nongkhai-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nong Khai Provincial Open Data Portal |
| **Nonthaburi Local Government Open Data Portal** (`portal-nonthaburi-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Nonthaburi Local Government Open Data Portal |
| **Nonthaburi Provincial Open Data Portal** (`portal-nonthaburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Nonthaburi Provincial Open Data Portal |
| **North Carolina State Demographer Data** (`portal-demography-osbm-nc-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — North Carolina State Demographer Data |
| **Northern Ireland Open Data - Open Data Portal** (`portal-admin-opendatani-gov-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Northern Ireland Open Data - Open Data Portal |
| **Northern Powergrid Open Data Portal** (`portal-northernpowergrid-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Northern Powergrid Open Data Portal |
| **Northern Territory Government Open Data Portal** (`portal-data-nt-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — Northern Territory Government Open Data Portal |
| **Not explicitly stated on provided page Open data portal** (`portal-dataratp2-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Not explicitly stated on provided page Open data portal |
| **NSW Flood Data Portal** (`portal-flooddata-ses-nsw-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — NSW Flood Data Portal |
| **nterpolilli Open Data Portal** (`portal-nterpolilli-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — nterpolilli Open Data Portal |
| **NUM Open Data** (`portal-data-num-edu-mn`) | `datasets.search` | Check the license on each dataset before reuse. — NUM Open Data |
| **NXPO Data Catalog** (`portal-gdcatalog-nxpo-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — NXPO Data Catalog |
| **NYC Open Data Portal** (`portal-data-cityofnewyork-us`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — NYC Open Data Portal |
| **OAI-PMH repositories** (`oai`) | `repository.identify`, `records.list`, `records.get` | Repository and record-level licenses vary — OAI-PMH repository publisher |
| **Observatoire du climat - Toulouse Métropole** (`portal-observatoire-climat-toulouse-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Observatoire du climat - Toulouse Métropole |
| **Observatorio Medioambiental La Plata** (`portal-omlp-sedici-unlp-edu-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Observatorio Medioambiental La Plata |
| **Observatorio Tecnológico Mar de Cortés** (`portal-ot-fmc-unison-mx`) | `datasets.search` | Check the license on each dataset before reuse. — Observatorio Tecnológico Mar de Cortés |
| **Observatory on Procurement** (`portal-achat-public-data-bretagne-bzh`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Observatory on Procurement |
| **OCEPR - Open Data** (`portal-data-oce-pr-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OCEPR - Open Data |
| **Octopus Open Data** (`portal-www-odata-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Octopus Open Data |
| **ODDS 93 - Observatoire Départemental des Données Sociales** (`portal-observatoire-odds93-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ODDS 93 - Observatoire Départemental des Données Sociales |
| **ODEPA - Portal de Datos Abiertos** (`portal-datos-odepa-gob-cl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ODEPA - Portal de Datos Abiertos |
| **ODISSEI Portal** (`portal-portal-odissei-nl`) | `datasets.search` | Check the license on each dataset before reuse. — ODISSEI Portal |
| **Odissé - Open Data des indicateurs en santé** (`portal-odisse-santepubliquefrance-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Odissé - Open Data des indicateurs en santé |
| **Odprti podatki Slovenije** (`portal-podatki-gov-si`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Odprti podatki Slovenije |
| **ODWB - Open Data Wallonie-Bruxelles** (`portal-www-odwb-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ODWB - Open Data Wallonie-Bruxelles |
| **Offene Daten aus Hessen** (`portal-opendata-hessen-de`) | `datasets.search` | Check the license on each dataset before reuse. — Offene Daten aus Hessen |
| **OffenesDatenPortal Open Data Portal** (`portal-www-offenesdatenportal-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OffenesDatenPortal Open Data Portal |
| **Office of Agricultural Economics Data Catalog** (`portal-catalog-oae-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Office of Agricultural Economics Data Catalog |
| **Office of the Basic Education Commission Ministry of Education data catalog** (`portal-opendata-obec-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Office of the Basic Education Commission Ministry of Education data catalog |
| **Office of the Cane and Sugar Board, Thailand Open Data Portal** (`portal-catalog-ocsb-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Office of the Cane and Sugar Board, Thailand Open Data Portal |
| **Office of the Consumer Protection Board (OCPB), Thailand Open Data Portal** (`portal-ocpb-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Office of the Consumer Protection Board (OCPB), Thailand Open Data Portal |
| **Office of the General Treasurer Data Portal** (`portal-data-treasury-ri-gov`) | `datasets.search` | Check the license on each dataset before reuse. — Office of the General Treasurer Data Portal |
| **ofgl catalog** (`portal-data-ofgl-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ofgl catalog |
| **OGSL/SLGO Data catalogue** (`portal-catalogue-ogsl-ca`) | `datasets.search` | Check the license on each dataset before reuse. — OGSL/SLGO Data catalogue |
| **Ohio Court of Claims Open Data** (`portal-data-ohiocourtofclaims-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ohio Court of Claims Open Data |
| **Ohio State TDAI Data Commons** (`portal-datacommons-tdai-osu-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Ohio State TDAI Data Commons |
| **Oil Sands Monitoring Data Catalogue** (`portal-osmdatacatalog-alberta-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Oil Sands Monitoring Data Catalogue |
| **Oklahoma Data Catalog** (`portal-data-ok-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Oklahoma Data Catalog |
| **Ombudsman Data Catalog** (`portal-data-ombudsman-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ombudsman Data Catalog |
| **Ontario Data Catalogue** (`portal-data-ontario-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ontario Data Catalogue |
| **Open Bridgeport** (`portal-bridgeportct-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Bridgeport |
| **Open Data - Saint-Pierre-du-Perray catalog** (`portal-data-saint-pierre-du-perray-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data - Saint-Pierre-du-Perray catalog |
| **Open Data - Universidad de Almeria** (`portal-opendata-ual-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data - Universidad de Almeria |
| **Open Data - working together for an attractive public transport Switzerland** (`portal-data-sbb-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data - working together for an attractive public transport Switzerland |
| **Open Data @ UCLouvain** (`portal-dataverse-uclouvain-be`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data @ UCLouvain |
| **Open Data Aceh Selatan** (`portal-data-acehselatankab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Aceh Selatan |
| **Open Data Aceh Tamiang** (`portal-data-acehtamiangkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Aceh Tamiang |
| **Open Data Aceh Timur** (`portal-data-acehtimurkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Aceh Timur |
| **Open Data Agglomeration Montargoise** (`portal-data-agglo-montargoise-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Agglomeration Montargoise |
| **Open Data Aragon** (`portal-opendata-aragon-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Aragon |
| **Open Data Barcelona** (`portal-opendata-ajuntament-barcelona-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Barcelona |
| **Open Data Batang** (`portal-data-batangkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Batang |
| **Open Data Baton Rouge** (`portal-data-brla-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Baton Rouge |
| **Open Data Bologna - Comune di Bologna** (`portal-opendata-comune-bologna-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Bologna - Comune di Bologna |
| **Open Data CANGT** (`portal-opendata-cangt-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data CANGT |
| **Open Data CARA - Agglomération Royan Atlantique** (`portal-data-agglo-royan-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data CARA - Agglomération Royan Atlantique |
| **Open Data Catalog Armenia** (`portal-data-opendata-am`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Catalog Armenia |
| **Open Data CC Autour de Chenonceaux Bléré-Val de Cher** (`portal-data-cc-autourdechenonceaux-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data CC Autour de Chenonceaux Bléré-Val de Cher |
| **Open Data CCPHVA** (`portal-ccphva-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data CCPHVA |
| **Open Data Center (MHESI Open Data)** (`portal-data-mhesi-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Center (MHESI Open Data) |
| **Open Data City of Brussels** (`portal-opendata-brussel-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data City of Brussels |
| **Open Data Clermont-Ferrand** (`portal-opendata-clermont-ferrand-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Clermont-Ferrand |
| **Open Data Comune di Napoli** (`portal-dati-comune-napoli-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Comune di Napoli |
| **Open Data Comune di Reggio Emilia** (`portal-opendata-comune-re-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Comune di Reggio Emilia |
| **Open Data Corfu** (`portal-ckan-opendatacorfu-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Corfu |
| **Open Data Cœur de France** (`portal-opendata-cc-coeurdefrance-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Cœur de France |
| **Open Data de la région académique Hauts-de-France** (`portal-hauts-de-france-dataeducation-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data de la région académique Hauts-de-France |
| **Open Data de la région académique Occitanie** (`portal-occitanie-dataeducation-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data de la région académique Occitanie |
| **Open Data de la région académique Pays de la Loire** (`portal-pays-de-la-loire-dataeducation-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data de la région académique Pays de la Loire |
| **Open Data del Gobierno de Canarias** (`portal-datos-canarias-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data del Gobierno de Canarias |
| **Open Data dell'Università di Foggia** (`portal-opendata-unifg-it`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data dell'Università di Foggia |
| **Open Data DK** (`portal-admin-opendata-dk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data DK |
| **Open Data Dortmund** (`portal-open-data-dortmund-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Dortmund |
| **Open Data du TCO** (`portal-data-tco-re`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data du TCO |
| **Open Data Dunkerque Agglomération catalog** (`portal-data-dunkerque-agglo-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Dunkerque Agglomération catalog |
| **Open Data EDM catalog** (`portal-opendata-electricitedemayotte-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data EDM catalog |
| **Open Data EMT** (`portal-datos-emtmadrid-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data EMT |
| **Open Data ENEA** (`portal-dati-enea-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data ENEA |
| **Open data Enseignement supérieur, Recherche et Innovation** (`portal-data-enseignementsup-recherche-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data Enseignement supérieur, Recherche et Innovation |
| **Open Data Federal Communications Comission** (`portal-opendata-fcc-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Federal Communications Comission |
| **Open Data Finder** (`open-data-finder`) | `datasets.find` | Check the license on each dataset before reuse. — Socrata Discovery API and each dataset's publisher |
| **Open Data Fluvius** (`portal-opendata-fluvius-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Fluvius |
| **Open data for nature-based solutions to hydro-meteo risks (Operandum project open data)** (`portal-data-catalogue-operandum-project-eu`) | `datasets.search` | Check the license on each dataset before reuse. — Open data for nature-based solutions to hydro-meteo risks (Operandum project open data) |
| **Open Data from the Federal Agency for Agriculture and Food (Germany)** (`portal-open-data-ble-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data from the Federal Agency for Agriculture and Food (Germany) |
| **Open Data FVG - Regione Autonoma Friuli Venezia Giulia** (`portal-www-dati-friuliveneziagiulia-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data FVG - Regione Autonoma Friuli Venezia Giulia |
| **Open Data Government of Yukon** (`portal-open-yukon-ca`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Government of Yukon |
| **Open Data Grand Chambord** (`portal-www-data-grandchambord-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Grand Chambord |
| **Open Data Greifswald** (`portal-opendata-greifswald-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Greifswald |
| **Open Data Grobogan** (`portal-data-grobogan-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Grobogan |
| **Open Data Haute-Garonne catalog** (`portal-data-haute-garonne-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Haute-Garonne catalog |
| **Open Data Hauts-de-Seine catalog** (`portal-opendata-hauts-de-seine-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Hauts-de-Seine catalog |
| **Open Data Hub Growthfund** (`portal-catalog-growthfund-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Hub Growthfund |
| **Open Data Imizu City** (`portal-opendata-city-imizu-toyama-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Imizu City |
| **Open Data Kab. Simeulue** (`portal-data-simeuluekab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Kab. Simeulue |
| **Open Data Kabupaten Barito Timur** (`portal-data-baritotimurkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kabupaten Barito Timur |
| **Open Data Kabupaten Boven Digoel** (`portal-opendata-bovendigoelkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kabupaten Boven Digoel |
| **Open Data Kabupaten Brebes** (`portal-opendata-brebeskab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kabupaten Brebes |
| **Open Data Kabupaten Demak** (`portal-data-demakkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kabupaten Demak |
| **Open Data Kanton Thurgau catalog** (`portal-data-tg-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Kanton Thurgau catalog |
| **Open Data KC** (`portal-data-kcmo-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data KC |
| **Open Data Kebumen Kabupaten** (`portal-opendata-kebumenkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kebumen Kabupaten |
| **Open Data Klaten** (`portal-opendata-klaten-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Klaten |
| **Open Data Kota Langsa** (`portal-data-langsakota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Kota Langsa |
| **Open Data Kota Payakumbuh** (`portal-data-payakumbuhkota-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Kota Payakumbuh |
| **Open Data Kota Yogyakarta** (`portal-dataset-jogjakota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Kota Yogyakarta |
| **Open Data Kubu Raya** (`portal-opendata-kuburayakab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Kubu Raya |
| **Open Data L'Aquila - portale CKAN** (`portal-ckan-opendatalaquila-it`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data L'Aquila - portale CKAN |
| **Open Data La Roche-sur-Yon catalog** (`portal-data-larochesuryon-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data La Roche-sur-Yon catalog |
| **Open Data Latih di Aceh** (`portal-datalatih-siat-web-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Latih di Aceh |
| **Open Data Liege** (`portal-opendata-liege-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Liege |
| **Open Data Lombardia** (`portal-www-dati-lombardia-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Lombardia |
| **Open data Melun Val de Seine** (`portal-data-melunvaldeseine-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data Melun Val de Seine |
| **Open Data Ministro per la Pubblica Amministrazione** (`portal-dati-coll-dfp-gov-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Ministro per la Pubblica Amministrazione |
| **Open data Morbihan (opendata56.fr)** (`portal-opendata56-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data Morbihan (opendata56.fr) |
| **Open data National Research Agency (NRCT)** (`portal-catalog-data-nrct-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data National Research Agency (NRCT) |
| **Open Data NC** (`portal-data-gouv-nc`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data NC |
| **Open Data Nepal** (`portal-api-opendatanepal-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Nepal |
| **Open Data New Brunswick** (`portal-gnb-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data New Brunswick |
| **Open Data Occitanie** (`portal-data-laregion-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Occitanie |
| **Open Data OEPNV** (`portal-www-opendata-oepnv-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data OEPNV |
| **Open Data Office of the Council of State (OCSB), Thailand** (`portal-opendata-ocsb-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Office of the Council of State (OCSB), Thailand |
| **Open Data Pakistan** (`portal-opendata-com-pk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Pakistan |
| **Open Data Pemerintah Kabupaten Dairi** (`portal-data-dairikab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Pemerintah Kabupaten Dairi |
| **Open Data Pemerintah Kota Samarinda** (`portal-opendata-samarindakota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Pemerintah Kota Samarinda |
| **Open Data Pennsylvania** (`portal-data-pa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Pennsylvania |
| **Open Data PETIC** (`portal-petic-dcomp-ufs-br`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data PETIC |
| **Open Data Portaal - Stad Brugge** (`portal-data-brugge-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portaal - Stad Brugge |
| **Open Data Portal - Assembly of the Republic of North Macedonia** (`portal-opendata-sobranie-mk`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal - Assembly of the Republic of North Macedonia |
| **Open data portal - Municipio de Bahía Blanca** (`portal-datos-bahia-gob-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Open data portal - Municipio de Bahía Blanca |
| **Open data portal - Tribunal Superior de Justicia de la Ciudad** (`portal-datos-tsjbaires-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Open data portal - Tribunal Superior de Justicia de la Ciudad |
| **Open Data Portal Aachen** (`portal-offenedaten-aachen-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal Aachen |
| **Open data portal Castellón Provincial Council** (`portal-datosabiertos-dipcas-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data portal Castellón Provincial Council |
| **Open Data Portal der Stadt Bochum** (`portal-bochum-opendata-ruhr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal der Stadt Bochum |
| **Open Data Portal der Stadt St.Gallen** (`portal-daten-stadt-sg-ch`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal der Stadt St.Gallen |
| **Open Data Portal des Kantons St.Gallen und seiner Gemeinden** (`portal-daten-sg-ch`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal des Kantons St.Gallen und seiner Gemeinden |
| **Open Data Portal for Monitoring and Evaluating Government Projects under National Strategy** (`portal-opendata-nesdc-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal for Monitoring and Evaluating Government Projects under National Strategy |
| **Open Data Portal Metropole Ruhr** (`portal-opendata-ruhr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal Metropole Ruhr |
| **Open Data Portal München** (`portal-opendata-muenchen-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal München |
| **Open Data Portal of Azerbaijan** (`portal-admin-opendata-az`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal of Azerbaijan |
| **Open Data Portal of Geneva Public Transport** (`portal-opendata-tpg-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of Geneva Public Transport |
| **Open Data Portal of North Macedonia** (`portal-data-gov-mk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of North Macedonia |
| **Open Data Portal of Stavanger Municipality** (`portal-opencom-no`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of Stavanger Municipality |
| **Open Data Portal of the Kyrgyz Republic** (`portal-data-gov-kg`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of the Kyrgyz Republic |
| **Open Data Portal of the Mesolongi Lagoon Management Agency** (`portal-opendata-fdlmes-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal of the Mesolongi Lagoon Management Agency |
| **Open Data Portal of the Municipality of Agrinio** (`portal-opendata-agrinio-gov-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of the Municipality of Agrinio |
| **Open Data Portal of the Municipality of Chalandri** (`portal-opendata-chalandri-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal of the Municipality of Chalandri |
| **Open Data portal of the municipality of Eindhoven** (`portal-data-eindhoven-nl`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data portal of the municipality of Eindhoven |
| **Open Data Portal of the Municipality of Patras** (`portal-catalog-data-patras-gr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal of the Municipality of Patras |
| **Open Data portal of the municipality of The Hague** (`portal-den-haag-opendata-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data portal of the municipality of The Hague |
| **Open Data Portal Ruhr** (`portal-opendata-metropoleruhr-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal Ruhr |
| **Open Data Portal Ruhr** (`portal-opendata-rvr-ruhr`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal Ruhr |
| **Open Data Portal Stadt Olpe** (`portal-opendata-olpe-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Portal Stadt Olpe |
| **Open Data Portal Würzburg catalog** (`portal-opendata-wuerzburg-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal Würzburg catalog |
| **Open Data Portal | OpenData Buffalo** (`portal-data-buffalony-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal | OpenData Buffalo |
| **Open Data Portal | Queensland Government** (`portal-www-data-qld-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal | Queensland Government |
| **Open Data Portal – Corona Open Performance** (`portal-corstat-coronaca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal – Corona Open Performance |
| **Open Data Portal – FPISC Reports – Permitting Data Platform** (`portal-data-permits-performance-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Portal – FPISC Reports – Permitting Data Platform |
| **Open Data Porto di Taranto** (`portal-dati-port-taranto-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Porto di Taranto |
| **Open Data Provinsi Papua Barat** (`portal-data-papuabaratprov-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Provinsi Papua Barat |
| **Open Data Regione Liguria** (`portal-dati-regione-liguria-it`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Regione Liguria |
| **Open Data Rennes Métropole** (`portal-data-rennesmetropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Rennes Métropole |
| **Open Data Rete Civica Bolzano** (`portal-dati-retecivica-bz-it`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Rete Civica Bolzano |
| **Open Data Rotterdam** (`portal-data-rotterdam-nl`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Rotterdam |
| **Open Data Région Pays de la Loire catalog** (`portal-data-paysdelaloire-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Région Pays de la Loire catalog |
| **Open Data Réseaux Énergies (ODRÉ)** (`portal-odre-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Réseaux Énergies (ODRÉ) |
| **Open Data Seine-Saint-Denis** (`portal-data-seinesaintdenis-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Seine-Saint-Denis |
| **Open Data Sidoarjo** (`portal-opendata-sidoarjokab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Sidoarjo |
| **Open Data Smart Mannheim** (`portal-opendata-smartmannheim-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Smart Mannheim |
| **Open Data Tirana** (`portal-ckan-tirana-al`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Tirana |
| **Open Data Umea** (`portal-opendata-umea-se`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Umea |
| **Open Data UniBw M** (`portal-open-data-unibw-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data UniBw M |
| **Open data van de Overheid** (`portal-data-overheid-nl`) | `datasets.search` | Check the license on each dataset before reuse. — Open data van de Overheid |
| **Open Data Veneto** (`portal-dati-veneto-it`) | `datasets.search` | Check the license on each dataset before reuse. — Open Data Veneto |
| **Open Data Wallonie-Bruxelles (ODWB)** (`portal-digitalwallonia-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Wallonie-Bruxelles (ODWB) |
| **Open Data Zagreb** (`portal-data-zagreb-hr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Zagreb |
| **Open Data | City of Moreno Valley** (`portal-moreno-valley-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data | City of Moreno Valley |
| **Open Data Île-de-France Mobilités catalog** (`portal-data-iledefrance-mobilites-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data Île-de-France Mobilités catalog |
| **Open Data – opendata.maryland.gov** (`portal-opendata-maryland-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data – opendata.maryland.gov |
| **Open data — Western Parkland Councils (The Parks)** (`portal-data-theparks-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open data — Western Parkland Councils (The Parks) |
| **Open Data-Portal der Stadt Leipzig** (`portal-opendata-leipzig-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Data-Portal der Stadt Leipzig |
| **Open Dataportaal WEWIS** (`portal-opendata-wewis-vlaanderen-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Dataportaal WEWIS |
| **Open Forest Data Dataverse** (`portal-dataverse-openforestdata-pl`) | `datasets.search` | Check the license on each dataset before reuse. — Open Forest Data Dataverse |
| **Open Government Portal - Canada.ca** (`portal-open-canada-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Government Portal - Canada.ca |
| **Open mobiliteitsdata** (`portal-opendata-rdw-nl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open mobiliteitsdata |
| **Open Pierce County** (`portal-open-piercecountywa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Pierce County |
| **Open Reading – Open Data Reading** (`portal-data-readingpa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Reading – Open Data Reading |
| **Open Science DataHub** (`portal-datahub-openscience-eu`) | `datasets.search` | Check the license on each dataset before reuse. — Open Science DataHub |
| **Open State Foundation Open Data Portal** (`portal-data-openstate-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open State Foundation Open Data Portal |
| **Open Tree Base** (`portal-opentreebase-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open Tree Base |
| **Open-Data-Leitfaden Schleswig-Holstein** (`portal-opendata-schleswig-holstein-de`) | `datasets.search` | Check the license on each dataset before reuse. — Open-Data-Leitfaden Schleswig-Holstein |
| **Open.urssaf data catalog** (`portal-open-urssaf-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Open.urssaf data catalog |
| **openAFRICA Open Data Portal** (`portal-open-africa`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — openAFRICA Open Data Portal |
| **Opendata - Internet Society France catalog** (`portal-isoc-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Opendata - Internet Society France catalog |
| **OpenData - Regione Toscana** (`portal-dati-toscana-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData - Regione Toscana |
| **OpenData Aceh** (`portal-data-acehprov-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData Aceh |
| **Opendata Comune di Bari** (`portal-opendata-comune-bari-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Opendata Comune di Bari |
| **Opendata Comune di Fano** (`portal-opendata-comune-fano-pu-it`) | `datasets.search` | Check the license on each dataset before reuse. — Opendata Comune di Fano |
| **OpenData Comune di Genova** (`portal-dati-comune-genova-it`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData Comune di Genova |
| **Opendata de Grand Paris Sud catalog** (`portal-data-grandparissud-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Opendata de Grand Paris Sud catalog |
| **Opendata de l’AFD – Accueil — Opendatasoft** (`portal-opendata-afd-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Opendata de l’AFD – Accueil — Opendatasoft |
| **Opendata del Comune di Forlì** (`portal-opendata-comune-forli-fc-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Opendata del Comune di Forlì |
| **OpenData della Città metropolitana di Roma Capitale** (`portal-opendata-cittametropolitanaroma-it`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData della Città metropolitana di Roma Capitale |
| **OpenData du Département des Hautes-Pyrénées** (`portal-hautespyrenees-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData du Département des Hautes-Pyrénées |
| **OpenData du Département des Hautes-Pyrénées** (`portal-opendata-ha-py-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData du Département des Hautes-Pyrénées |
| **OpenData EuroInfoSicilia** (`portal-opendata-euroinfosicilia-it`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData EuroInfoSicilia |
| **OPENDATA KABUPATEN SUKOHARJO** (`portal-data-sukoharjokab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — OPENDATA KABUPATEN SUKOHARJO |
| **OpenData Kreis Gütersloh** (`portal-opendata-kreis-guetersloh-de`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData Kreis Gütersloh |
| **OpenData Lecce** (`portal-dati-comune-lecce-it`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData Lecce |
| **OpenData MAIF** (`portal-opendata-groupemaif-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData MAIF |
| **OpenData Matera** (`portal-dati-comune-matera-it`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData Matera |
| **opendata Mauritius** (`portal-data-govmu-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — opendata Mauritius |
| **OpenData Milano** (`portal-dati-comune-milano-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData Milano |
| **OpenData Portal Gera** (`portal-opendata-gera-de`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData Portal Gera |
| **OpenData Rimini - Comune di Rimini** (`portal-opendata-comune-rimini-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData Rimini - Comune di Rimini |
| **OpenData Sicoval** (`portal-data-sicoval-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData Sicoval |
| **OpenData Stadt Mönchengladbach** (`portal-moenchengladbach-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData Stadt Mönchengladbach |
| **OpenData UMU** (`portal-datos-um-es`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData UMU |
| **OpenData UniBa** (`portal-opendata-uniba-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenData UniBa |
| **OpenData@Stuttgart** (`portal-opendata-stuttgart-de`) | `datasets.search` | Check the license on each dataset before reuse. — OpenData@Stuttgart |
| **OpendataFrance Open data portal** (`portal-opendatafrance-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpendataFrance Open data portal |
| **Opendatasoft Discovery Catalog** (`portal-discovery-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Opendatasoft Discovery Catalog |
| **OpenDataSoft Open Data Portal** (`portal-lguerriero-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenDataSoft Open Data Portal |
| **OpenEnergy Hub** (`portal-openenergyhub-ornl-gov`) | `datasets.search` | Check the license on each dataset before reuse. — OpenEnergy Hub |
| **OpenGA - Portale dei Dati Aperti della Giustizia Amministrativa** (`portal-openga-giustizia-amministrativa-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — OpenGA - Portale dei Dati Aperti della Giustizia Amministrativa |
| **Oregon Open Data** (`portal-data-oregon-gov`) | `datasets.search` | Check the license on each dataset before reuse. — Oregon Open Data |
| **Oscar — Istraživački podaci Univerziteta u Sarajevu** (`portal-oscar-open-unsa-ba`) | `datasets.search` | Check the license on each dataset before reuse. — Oscar — Istraživački podaci Univerziteta u Sarajevu |
| **OsnaData – Universität Osnabrück Data Catalog** (`portal-osnadata-ub-uni-osnabrueck-de`) | `datasets.search` | Check the license on each dataset before reuse. — OsnaData – Universität Osnabrück Data Catalog |
| **Otvoreni podaci Grada Prijedor** (`portal-opendataprijedor-ba`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Otvoreni podaci Grada Prijedor |
| **Otwarte Dane Gdynia** (`portal-otwartedane-gdynia-pl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Otwarte Dane Gdynia |
| **Outdooractive Open Data Portal** (`portal-www-opentourism-net`) | `datasets.search` | Check the license on each dataset before reuse. — Outdooractive Open Data Portal |
| **Pacific Spatial Solutions** (`portal-pacificspatial-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pacific Spatial Solutions |
| **Padang City Government Open Data Portal** (`portal-satudata-padang-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Padang City Government Open Data Portal |
| **Pandeglang Open Data Portal** (`portal-opendata-pandeglangkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Pandeglang Open Data Portal |
| **Paris Data** (`portal-opendata-paris-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Paris Data |
| **Parlamento de Canarias Open Data Portal** (`portal-datos-parcan-es`) | `datasets.search` | Check the license on each dataset before reuse. — Parlamento de Canarias Open Data Portal |
| **ParticipatoryLab Repository** (`portal-repository-participatorylab-org`) | `datasets.search` | Check the license on each dataset before reuse. — ParticipatoryLab Repository |
| **Pathum Thani Local Government Open Data Portal** (`portal-pathumthani-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Pathum Thani Local Government Open Data Portal |
| **Pathum Thani Provincial Open Data Portal** (`portal-pathumthani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pathum Thani Provincial Open Data Portal |
| **Pattani Local Government Open Data Portal** (`portal-pattani-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Pattani Local Government Open Data Portal |
| **Pattani Provincial Open Data Portal** (`portal-pattani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pattani Provincial Open Data Portal |
| **Pattaya Data Platform** (`portal-data-pattaya-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pattaya Data Platform |
| **Peclet Technology data portal** (`portal-data-peclet-com-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Peclet Technology data portal |
| **PEI DEDE Catalog** (`portal-pei-dede-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — PEI DEDE Catalog |
| **Peking University Open Research Data** (`portal-opendata-pku-edu-cn`) | `datasets.search` | Check the license on each dataset before reuse. — Peking University Open Research Data |
| **Pemerintah Kabupaten Aceh Barat Open Data Portal** (`portal-data-acehbaratkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pemerintah Kabupaten Aceh Barat Open Data Portal |
| **Pemerintah Kabupaten Aceh Jaya Open Data Portal** (`portal-data-acehjayakab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pemerintah Kabupaten Aceh Jaya Open Data Portal |
| **Pemerintah Kabupaten Kampar Open Data Portal** (`portal-data-kamparkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Pemerintah Kabupaten Kampar Open Data Portal |
| **PEPR MOBIDEC CKAN** (`portal-ckan-pepr-mobidec-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — PEPR MOBIDEC CKAN |
| **Performance Carson City Dashboard – Performance Carson City Dashboard** (`portal-carsoncity-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Performance Carson City Dashboard – Performance Carson City Dashboard |
| **Pesisir Selatan Regency Government Open Data Portal** (`portal-data-pesisirselatankab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pesisir Selatan Regency Government Open Data Portal |
| **Phangnga Provincial Open Data Portal** (`portal-phangnga-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Phangnga Provincial Open Data Portal |
| **Phatthalung Provincial Open Data Portal** (`portal-phatthalung-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phatthalung Provincial Open Data Portal |
| **Phayao Local Government Open Data Portal** (`portal-phayao-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Phayao Local Government Open Data Portal |
| **Phayao Provincial Open Data Portal** (`portal-phayao-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phayao Provincial Open Data Portal |
| **Phetchabun Provincial Open Data Portal** (`portal-phetchabun-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phetchabun Provincial Open Data Portal |
| **Phetchaburi Provincial Open Data Portal** (`portal-phetchaburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phetchaburi Provincial Open Data Portal |
| **Phichit Provincial Open Data Portal** (`portal-phichit-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Phichit Provincial Open Data Portal |
| **Phitsanulok Provincial Open Data Portal** (`portal-phitsanulok-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phitsanulok Provincial Open Data Portal |
| **Phra Nakhon Si Ayutthaya Local Government Open Data Portal** (`portal-phranakhonsiayutthaya-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Phra Nakhon Si Ayutthaya Local Government Open Data Portal |
| **Phra Nakhon Si Ayutthaya Provincial Open Data Portal** (`portal-phranakhonsiayutthaya-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phra Nakhon Si Ayutthaya Provincial Open Data Portal |
| **Phrae Provincial Open Data Portal** (`portal-phrae-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phrae Provincial Open Data Portal |
| **Phuket Provincial Open Data Portal** (`portal-phuket-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Phuket Provincial Open Data Portal |
| **Pidie Regency Government (Pemerintah Kabupaten Pidie) Open Data Portal** (`portal-data-pidiekab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pidie Regency Government (Pemerintah Kabupaten Pidie) Open Data Portal |
| **Pierce County, WA Data Catalog** (`portal-internal-open-piercecountywa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pierce County, WA Data Catalog |
| **Pilot Data Portal - Laos** (`portal-pilot-data-gov-la`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Pilot Data Portal - Laos |
| **Plataforma de Datos Abiertos de la Prefectura del Carchi** (`portal-datosabiertos-carchi-gob-ec`) | `datasets.search` | Check the license on each dataset before reuse. — Plataforma de Datos Abiertos de la Prefectura del Carchi |
| **Plataforma Nacional de Datos Abiertos del Perú** (`portal-catalogo-datosabiertos-gob-pe`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Plataforma Nacional de Datos Abiertos del Perú |
| **Plataforma VLCi** (`portal-opendata-valencia-iotplatform-telefonica-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Plataforma VLCi |
| **Plateforme ouverte des données Éducation, Sports et Jeunesse** (`portal-data-education-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Plateforme ouverte des données Éducation, Sports et Jeunesse |
| **Plateforme Regionale de Connectivite Digital Wallonia** (`portal-prc-digitalwallonia-be`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Plateforme Regionale de Connectivite Digital Wallonia |
| **Plymouth Data Place - Open Data Portal** (`portal-plymouth-thedata-place`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Plymouth Data Place - Open Data Portal |
| **PMD Dataportal** (`portal-dataportal-material-digital-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — PMD Dataportal |
| **PNDB — Pôle National de Données de Biodiversité** (`portal-www-pndb-fr`) | `datasets.search` | Check the license on each dataset before reuse. — PNDB — Pôle National de Données de Biodiversité |
| **POLEN DataHub** (`portal-datahub-polen-fccn-pt`) | `datasets.search` | Check the license on each dataset before reuse. — POLEN DataHub |
| **Polish Polar Data Base** (`portal-polar-cenagis-edu-pl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Polish Polar Data Base |
| **PolyU Research Data Repository** (`portal-researchdata-lib-polyu-edu-hk`) | `datasets.search` | Check the license on each dataset before reuse. — PolyU Research Data Repository |
| **PONDERFUL Information Platform** (`portal-dataportal-ponderful-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — PONDERFUL Information Platform |
| **Ponferrada 3.0 Open Data Catalog** (`portal-opendata-ponferrada-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ponferrada 3.0 Open Data Catalog |
| **Portail ACPR REGAFI/REFASSU** (`portal-www-regafi-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail ACPR REGAFI/REFASSU |
| **Portail de donnees Fribourg** (`portal-opendata-fr-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail de donnees Fribourg |
| **Portail Open Data - Données ouvertes du Maroc** (`portal-www-data-gov-ma`) | `datasets.search` | Check the license on each dataset before reuse. — Portail Open Data - Données ouvertes du Maroc |
| **Portail Open Data de Chaville** (`portal-chaville-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail Open Data de Chaville |
| **Portail Open Data de La Réunion catalog** (`portal-data-regionreunion-com`) | `datasets.search` | Check the license on each dataset before reuse. — Portail Open Data de La Réunion catalog |
| **Portail Open Data de la Ville de Fleury-sur-Orne catalog** (`portal-data-fleurysurorne-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail Open Data de la Ville de Fleury-sur-Orne catalog |
| **Portail Open data mutualisé de Nice Côte d'Azur** (`portal-opendata-nicecotedazur-org`) | `datasets.search` | Check the license on each dataset before reuse. — Portail Open data mutualisé de Nice Côte d'Azur |
| **Portail Open Data Orléans Métropole catalog** (`portal-data-orleans-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail Open Data Orléans Métropole catalog |
| **Portail Opendata Caisse des Dépôts catalog** (`portal-opendata-caissedesdepots-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail Opendata Caisse des Dépôts catalog |
| **Portail OpenData de Savigny-le-Temple catalog** (`portal-data-savigny-le-temple-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portail OpenData de Savigny-le-Temple catalog |
| **Portail OpenData Tefenua** (`portal-trouver-crige-paca-org`) | `datasets.search` | Check the license on each dataset before reuse. — Portail OpenData Tefenua |
| **Portal Abertos da Consellería de Sanidade** (`portal-abertos-sergas-gal`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Abertos da Consellería de Sanidade |
| **Portal Belitung Satu Data** (`portal-data-belitung-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Belitung Satu Data |
| **Portal Dados Abertos CVM** (`portal-dados-cvm-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Dados Abertos CVM |
| **Portal Data Kabupaten Magelang** (`portal-opendata-magelangkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Data Kabupaten Magelang |
| **Portal Data Kementerian Hukum** (`portal-portal-data-kemenkum-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Data Kementerian Hukum |
| **Portal Data Kota Tangerang Selatan** (`portal-data-tangerangselatankota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Data Kota Tangerang Selatan |
| **Portal de dades obertes de Ferrocarrils de la Generalitat de Catalunya** (`portal-dadesobertes-fgc-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de dades obertes de Ferrocarrils de la Generalitat de Catalunya |
| **Portal de Dades Obertes de l'Ajuntament de Valls** (`portal-dadesobertes-valls-cat`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dades Obertes de l'Ajuntament de Valls |
| **Portal de Dados Abertos - Portal do Munícipe (Porto)** (`portal-dadosabertos-cm-porto-pt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos - Portal do Munícipe (Porto) |
| **Portal de Dados Abertos ANTT** (`portal-dados-antt-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos ANTT |
| **Portal de Dados Abertos da Cidade de São Paulo** (`portal-dados-prefeitura-sp-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos da Cidade de São Paulo |
| **Portal de Dados Abertos da Embratur** (`portal-dadosabertos-embratur-com-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos da Embratur |
| **Portal de Dados Abertos da Paraíba** (`portal-dados-pb-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos da Paraíba |
| **Portal de Dados Abertos da Prefeitura de Mogi das Cruzes** (`portal-dados-mogidascruzes-sp-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos da Prefeitura de Mogi das Cruzes |
| **Portal de Dados Abertos da SEEDF** (`portal-data-se-df-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos da SEEDF |
| **Portal de Dados Abertos da UFES** (`portal-dados-ufes-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos da UFES |
| **Portal de Dados Abertos da UFFS** (`portal-dados-uffs-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos da UFFS |
| **Portal de Dados Abertos da UFMA** (`portal-dadosabertos-ufma-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos da UFMA |
| **Portal de Dados Abertos de Mato Grosso** (`portal-dadosabertos-mt-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos de Mato Grosso |
| **Portal de Dados Abertos de Mato Grosso do Sul** (`portal-www-dados-ms-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos de Mato Grosso do Sul |
| **Portal de Dados Abertos de Pernambuco** (`portal-dados-pe-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos de Pernambuco |
| **Portal de Dados Abertos de Serviço Florestal Brasileiro** (`portal-dados-florestal-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos de Serviço Florestal Brasileiro |
| **Portal de Dados Abertos do Acre** (`portal-dados-ac-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Acre |
| **Portal de Dados Abertos do Banco Central do Brasil** (`portal-dadosabertos-bcb-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Banco Central do Brasil |
| **Portal de Dados Abertos do BNDES** (`portal-dadosabertos-bndes-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos do BNDES |
| **Portal de Dados Abertos do Estado de Minas Gerais** (`portal-dados-mg-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Estado de Minas Gerais |
| **Portal de Dados Abertos do Estado do Rio de Janeiro** (`portal-www-dadosabertos-rj-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Estado do Rio de Janeiro |
| **Portal de Dados Abertos do IFAL** (`portal-dadosabertos-ifal-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFAL |
| **Portal de Dados Abertos do IFFluminense** (`portal-dados-iff-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFFluminense |
| **Portal de Dados Abertos do IFPA** (`portal-pda-ifpa-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFPA |
| **Portal de Dados Abertos do IFRN** (`portal-dados-ifrn-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFRN |
| **Portal de Dados Abertos do IFRS** (`portal-dados-ifrs-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFRS |
| **Portal de Dados Abertos do IFTM** (`portal-dadosabertos-iftm-edu-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados Abertos do IFTM |
| **Portal de Dados Abertos do Instituto Federal de Roraima** (`portal-dados-ifrr-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Instituto Federal de Roraima |
| **Portal de Dados Abertos do Instituto Federal do Tocantins** (`portal-dados-ifto-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Instituto Federal do Tocantins |
| **Portal de Dados Abertos do Instituto Nacional do Seguro Social - INSS** (`portal-dadosabertos-inss-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Instituto Nacional do Seguro Social - INSS |
| **Portal de Dados Abertos do Ministério da Agricultura, Pecuária e Abastecimento** (`portal-dados-agricultura-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do Ministério da Agricultura, Pecuária e Abastecimento |
| **Portal de Dados Abertos do MMA:** (`portal-dados-mma-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do MMA: |
| **Portal de Dados Abertos do STJ** (`portal-dadosabertos-web-stj-jus-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do STJ |
| **Portal de Dados Abertos do TSE** (`portal-dadosabertos-tse-jus-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados Abertos do TSE |
| **Portal de Dados da Cultura** (`portal-dados-cultura-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Dados da Cultura |
| **Portal de Dados da Universidade Federal de Juiz de Fora** (`portal-dados-ufjf-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Dados da Universidade Federal de Juiz de Fora |
| **Portal de dados estruturados do Instituto de Pesquisas Jardim Botânico do Rio de Janeiro** (`portal-ckan-jbrj-gov-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de dados estruturados do Instituto de Pesquisas Jardim Botânico do Rio de Janeiro |
| **Portal de Datos Abiertos** (`portal-datosabiertos-gob-go-cr`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos |
| **Portal de Datos Abiertos - Aguas de Alicante** (`portal-datosabiertos-back-aguasdealicante-es`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos - Aguas de Alicante |
| **Portal de datos abiertos - Junta de Andalucía** (`portal-www-juntadeandalucia-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de datos abiertos - Junta de Andalucía |
| **Portal de Datos Abiertos - Municipalidad de Gualeguaychú** (`portal-datosabiertos-gualeguaychu-gov-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos - Municipalidad de Gualeguaychú |
| **Portal de Datos Abiertos Alcalá de Henares** (`portal-opendata-ayto-alcaladehenares-es`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Alcalá de Henares |
| **Portal de Datos Abiertos Chiclana** (`portal-datosabiertos-chiclana-ogovsystem-com`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Chiclana |
| **Portal de Datos Abiertos Chile** (`portal-datos-gob-cl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Chile |
| **Portal de Datos Abiertos de Avellaneda** (`portal-datos-avellaneda-gob-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos de Avellaneda |
| **Portal de Datos Abiertos de Costa Rica** (`portal-datos-go-cr`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos de Costa Rica |
| **Portal de Datos Abiertos de la Ciudad de Mendoza** (`portal-ckan-ciudaddemendoza-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos de la Ciudad de Mendoza |
| **Portal de Datos Abiertos de la Comunidad de Madrid** (`portal-datos-comunidad-madrid`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos de la Comunidad de Madrid |
| **Portal de Datos Abiertos de la Pontificia Universidad Católica del Perú** (`portal-datos-pucp-edu-pe`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos de la Pontificia Universidad Católica del Perú |
| **Portal de datos abiertos del Ayuntamiento de Madrid** (`portal-datos-madrid-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de datos abiertos del Ayuntamiento de Madrid |
| **Portal de Datos Abiertos del Ayuntamiento de Vigo** (`portal-datos-ckan-vigo-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos del Ayuntamiento de Vigo |
| **Portal de Datos Abiertos del Estado de SLP** (`portal-datos-slp-gob-mx`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos del Estado de SLP |
| **Portal de Datos Abiertos del Gobierno de Misiones** (`portal-www-datos-misiones-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos del Gobierno de Misiones |
| **Portal de Datos Abiertos Diputación de Badajoz** (`portal-datosabiertos-dip-badajoz-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Diputación de Badajoz |
| **Portal de datos abiertos Diputación de Valencia** (`portal-opendata-dival-es`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de datos abiertos Diputación de Valencia |
| **Portal de Datos Abiertos INFOCDMX** (`portal-datosabiertos-infocdmx-org-mx`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Abiertos INFOCDMX |
| **Portal de Datos Abiertos Montevideo** (`portal-ckan-montevideo-gub-uy`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Montevideo |
| **Portal de Datos Abiertos Puertollano** (`portal-datosabiertos-puertollano-es`) | `datasets.search` | Check the license on each dataset before reuse. — Portal de Datos Abiertos Puertollano |
| **Portal de datos abiertos Santa Ana (CR)** (`portal-datosabiertos-santaana-go-cr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de datos abiertos Santa Ana (CR) |
| **Portal de Datos Justicia Argentina** (`portal-datos-jus-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Datos Justicia Argentina |
| **Portal de Gobierno Abierto de la Comunidad Foral de Navarra** (`portal-datosabiertos-navarra-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal de Gobierno Abierto de la Comunidad Foral de Navarra |
| **Portal Nacional de Datos Abiertos de la República Dominicana** (`portal-datos-gob-do`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Nacional de Datos Abiertos de la República Dominicana |
| **Portal Open Data del Consorcio de Transportes de Bizkaia** (`portal-data-ctb-eus`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Open Data del Consorcio de Transportes de Bizkaia |
| **Portal otvorenih podataka Nacionalne i sveučilišne knjižnice u Zagrebu** (`portal-data-nsk-hr`) | `datasets.search` | Check the license on each dataset before reuse. — Portal otvorenih podataka Nacionalne i sveučilišne knjižnice u Zagrebu |
| **Portal otvorenih podataka Općine Tešanj** (`portal-data-opcina-tesanj-ba`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal otvorenih podataka Općine Tešanj |
| **Portal Otwartych Danych Urzędu Miejskiego w Rajgrodzie** (`portal-otwartedane-umrajgrod-pl`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Otwartych Danych Urzędu Miejskiego w Rajgrodzie |
| **Portal Satu Data Denpasar** (`portal-satudata-denpasarkota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Satu Data Denpasar |
| **Portal Satu Data Kabupaten Agam** (`portal-data-agamkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Satu Data Kabupaten Agam |
| **Portal Satu Data Kabupaten Lamandau** (`portal-sadakala-lamandaukab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Satu Data Kabupaten Lamandau |
| **Portal Satu Data Kabupaten Malinau** (`portal-opendata-malinau-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Satu Data Kabupaten Malinau |
| **Portal Satu Data Kalimantan Timur** (`portal-data-kaltimprov-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Portal Satu Data Kalimantan Timur |
| **Portal Satu Data Kemenperin** (`portal-satudata-kemenperin-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal Satu Data Kemenperin |
| **Portal SISADA (Sistem Informasi Satu Data) Kota Pematangsiantar** (`portal-sisada-pematangsiantar-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portal SISADA (Sistem Informasi Satu Data) Kota Pematangsiantar |
| **Portal URBIS de Dados Abertos da Prefeitura de São Paulo** (`portal-dadosabertos-urbis-prefeitura-sp-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — Portal URBIS de Dados Abertos da Prefeitura de São Paulo |
| **Portale Dati Aperti Maggioli** (`portal-www-opendata-maggioli-cloud`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portale Dati Aperti Maggioli |
| **Portale dei Dati Aperti Comune di Deliceto** (`portal-dati-comune-deliceto-fg-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portale dei Dati Aperti Comune di Deliceto |
| **Portale Open Data AGCM** (`portal-dati-agcm-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Portale Open Data AGCM |
| **Portale Open Data del Parco Archeologico di Ercolano** (`portal-opendata-ercolano-cultura-gov-it`) | `datasets.search` | Check the license on each dataset before reuse. — Portale Open Data del Parco Archeologico di Ercolano |
| **Portale OpenData Bolzano** (`portal-data-civis-bz-it`) | `datasets.search` | Check the license on each dataset before reuse. — Portale OpenData Bolzano |
| **Portalul Guvernamental al Datelor Deschise** (`portal-dataset-gov-md`) | `datasets.search` | Check the license on each dataset before reuse. — Portalul Guvernamental al Datelor Deschise |
| **Prachin Buri Provincial Open Data Portal** (`portal-prachinburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Prachin Buri Provincial Open Data Portal |
| **Prachuap Khiri Khan Provincial Open Data Portal** (`portal-prachuapkhirikhan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Prachuap Khiri Khan Provincial Open Data Portal |
| **Prince George County, Md - Openpgc** (`portal-data-princegeorgescountymd-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Prince George County, Md - Openpgc |
| **Processos Organizacionais da UFS** (`portal-processosorganizacionais-ufs-br`) | `datasets.search` | Check the license on each dataset before reuse. — Processos Organizacionais da UFS |
| **ProcurDat** (`portal-procurdat-de`) | `datasets.search` | Check the license on each dataset before reuse. — ProcurDat |
| **Proyecto Enlaza - Open Data de la provincia de Córdoba** (`portal-eprinsa-opendata-e-admin-es`) | `datasets.search` | Check the license on each dataset before reuse. — Proyecto Enlaza - Open Data de la provincia de Córdoba |
| **Public by Opendatasoft** (`portal-public-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Public by Opendatasoft |
| **Publications | Queensland Government** (`portal-www-publications-qld-gov-au`) | `datasets.search` | Check the license on each dataset before reuse. — Publications | Queensland Government |
| **Pustaka Data Catalog** (`portal-dataset-pustakadata-id`) | `datasets.search` | Check the license on each dataset before reuse. — Pustaka Data Catalog |
| **Pôle National de Données de Biodiversité** (`portal-pndb-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Pôle National de Données de Biodiversité |
| **Qatar Open Data Portal** (`portal-www-data-gov-qa`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Qatar Open Data Portal |
| **Qualitative Data Repository - Data Catalog** (`portal-data-qdr-syr-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Qualitative Data Repository - Data Catalog |
| **Queensland Open Data (OpenDataSoft)** (`portal-queensland-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Queensland Open Data (OpenDataSoft) |
| **QUT Research Data Repository** (`portal-data-researchdatafinder-qut-edu-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — QUT Research Data Repository |
| **RADOGOST** (`portal-radogost-dariah-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RADOGOST |
| **Rally – Open Data Portal – Fulton Performance** (`portal-performance-fultoncountyga-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rally – Open Data Portal – Fulton Performance |
| **Rally – Open Data Portal – Open Data Framingham** (`portal-data-framinghamma-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rally – Open Data Portal – Open Data Framingham |
| **Ranong Provincial Open Data Portal** (`portal-ranong-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ranong Provincial Open Data Portal |
| **Ratchaburi Provincial Open Data Portal** (`portal-ratchaburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ratchaburi Provincial Open Data Portal |
| **RATP Open Data** (`portal-dataratp-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — RATP Open Data |
| **RATP Open Data Catalog** (`portal-data-ratp-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — RATP Open Data Catalog |
| **Rayong Provincial Open Data Portal** (`portal-rayong-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rayong Provincial Open Data Portal |
| **re@di OpenDataPortal** (`portal-opendata-readi-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — re@di OpenDataPortal |
| **RECETOX Data Catalogue** (`portal-ckan-recetox-cz`) | `datasets.search` | Check the license on each dataset before reuse. — RECETOX Data Catalogue |
| **REDU - Repositório de Dados de Pesquisa da Unicamp** (`portal-redu-unicamp-br`) | `datasets.search` | Check the license on each dataset before reuse. — REDU - Repositório de Dados de Pesquisa da Unicamp |
| **Regional Government of Vag Open Data Portal** (`portal-opendata-vag-de`) | `datasets.search` | Check the license on each dataset before reuse. — Regional Government of Vag Open Data Portal |
| **Regione Emilia-Romagna data** (`portal-dati-emilia-romagna-it`) | `datasets.search` | Check the license on each dataset before reuse. — Regione Emilia-Romagna data |
| **Regione Emilia-Romagna Data Catalog** (`portal-datacatalog-regione-emilia-romagna-it`) | `datasets.search` | Check the license on each dataset before reuse. — Regione Emilia-Romagna Data Catalog |
| **Regione Lazio Open Data** (`portal-dati-lazio-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Regione Lazio Open Data |
| **Región de Murcia datos abiertos** (`portal-datosabiertos-regiondemurcia-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Región de Murcia datos abiertos |
| **Rehovot Open Data Portal** (`portal-rehovot-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rehovot Open Data Portal |
| **RENFE Data Catalog** (`portal-data-renfe-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — RENFE Data Catalog |
| **Renmin University Social Science Data Platform** (`portal-cssd-ruc-edu-cn`) | `datasets.search` | Check the license on each dataset before reuse. — Renmin University Social Science Data Platform |
| **Repo4BASCAT** (`portal-repo4bascat-fokus-fraunhofer-de`) | `datasets.search` | Check the license on each dataset before reuse. — Repo4BASCAT |
| **Repo4Cat** (`portal-repository-nfdi4cat-org`) | `datasets.search` | Check the license on each dataset before reuse. — Repo4Cat |
| **RepOD (Repository for Open Data)** (`portal-repod-icm-edu-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RepOD (Repository for Open Data) |
| **Repositori Ilmiah Nasional, Badan Riset dan Inovasi Nasional** (`portal-data-brin-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Repositori Ilmiah Nasional, Badan Riset dan Inovasi Nasional |
| **Repositorio de datos - UTFSM** (`portal-dataset-usm-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de datos - UTFSM |
| **Repositorio de Datos Abiertos de Investigación (Redata)** (`portal-redata-anii-org-uy`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos Abiertos de Investigación (Redata) |
| **Repositorio de Datos Académicos RDA-UNR** (`portal-dataverse-unr-edu-ar`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos Académicos RDA-UNR |
| **Repositorio de Datos Científicos Datacocha** (`portal-datacocha-inaigem-gob-pe`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos Científicos Datacocha |
| **Repositorio de Datos de Investigación - Universidad Andrés Bello (Chile)** (`portal-repositoriodedatos-unab-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de Investigación - Universidad Andrés Bello (Chile) |
| **Repositorio de datos de investigación de la Universidad de Chile** (`portal-datos-uchile-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de datos de investigación de la Universidad de Chile |
| **Repositorio de Datos de Investigación Externado** (`portal-datos-uexternado-edu-co`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de Investigación Externado |
| **Repositorio de Datos de Investigación SUNAT** (`portal-microdatos-sunat-gob-pe`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de Investigación SUNAT |
| **Repositorio de Datos de Investigación Universidad Autónoma de Chile** (`portal-datos-uautonoma-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de Investigación Universidad Autónoma de Chile |
| **Repositorio de Datos de Investigación Universidad de Santiago de Chile** (`portal-datos-usach-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de Investigación Universidad de Santiago de Chile |
| **Repositorio de datos de la Universidad de Concepción** (`portal-datav-udec-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de datos de la Universidad de Concepción |
| **Repositorio de Datos de la Universidad del Pacífico (DatasetsUP)** (`portal-datasets-up-edu-pe`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos de la Universidad del Pacífico (DatasetsUP) |
| **Repositorio de Datos Pontificia Universidad Javeriana** (`portal-dataverse-javeriana-edu-co`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos Pontificia Universidad Javeriana |
| **Repositorio de Datos UCN** (`portal-datos-ucn-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos UCN |
| **Repositorio de Datos Universidad Distrital Francisco José de Caldas** (`portal-datosinvestigacion-udistrital-edu-co`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio de Datos Universidad Distrital Francisco José de Caldas |
| **Repositorio del Observatorio Metropolitano CentroGeo** (`portal-repositorio-observatoriogeo-mx`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Repositorio del Observatorio Metropolitano CentroGeo |
| **Repositorio Institucional de Conocimiento Genómico** (`portal-ricg-ccg-unam-mx`) | `datasets.search` | Check the license on each dataset before reuse. — Repositorio Institucional de Conocimiento Genómico |
| **Repositorio Institucional de Grupo Xcaret** (`portal-xtoria-grupoxcaret-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Repositorio Institucional de Grupo Xcaret |
| **Repositório de Dados Centro de Ciência de Dados Insper** (`portal-dataverse-datascience-insper-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Repositório de Dados Centro de Ciência de Dados Insper |
| **Repositório de Dados da Universidade do Minho** (`portal-datarepositorium-uminho-pt`) | `datasets.search` | Check the license on each dataset before reuse. — Repositório de Dados da Universidade do Minho |
| **Repositório de Dados de Pesquisa da UFG** (`portal-dadosdepesquisa-ufg-br`) | `datasets.search` | Check the license on each dataset before reuse. — Repositório de Dados de Pesquisa da UFG |
| **Repositório de Dados de Pesquisa do IBICT** (`portal-repositoriopesquisas-ibict-br`) | `datasets.search` | Check the license on each dataset before reuse. — Repositório de Dados de Pesquisa do IBICT |
| **Repositório SoilData** (`portal-repositorio-soildata-mapbiomas-org`) | `datasets.search` | Check the license on each dataset before reuse. — Repositório SoilData |
| **Research Data Repository - Ruhr-University Bochum (Plasmas with Complex Interactions)** (`portal-rdpcidat-ruhr-uni-bochum-de`) | `datasets.search` | Check the license on each dataset before reuse. — Research Data Repository - Ruhr-University Bochum (Plasmas with Complex Interactions) |
| **Research Data Repository Universidad de los Andes** (`portal-datos-uandes-cl`) | `datasets.search` | Check the license on each dataset before reuse. — Research Data Repository Universidad de los Andes |
| **ResourceData** (`portal-www-resourcedata-org`) | `datasets.search` | Check the license on each dataset before reuse. — ResourceData |
| **Revenue Department Data Catalog** (`portal-data-rd-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Revenue Department Data Catalog |
| **Rhein-Kreis Neuss Open Data Portal** (`portal-opendata-rhein-kreis-neuss-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rhein-Kreis Neuss Open Data Portal |
| **Richmond GeoHub / data.richmondgov.com** (`portal-data-richmondgov-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Richmond GeoHub / data.richmondgov.com |
| **RIMES CKAN Data Portal** (`portal-ckan-rimes-int`) | `datasets.search` | Check the license on each dataset before reuse. — RIMES CKAN Data Portal |
| **Ris Orangis** (`portal-risorangis-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ris Orangis |
| **Riset Ekspedisi Indonesia** (`portal-ekspedisi-data-brin-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Riset Ekspedisi Indonesia |
| **Rishon LeZion Open Data Portal** (`portal-rishonlezion-datacity-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Rishon LeZion Open Data Portal |
| **Riverside County Open Data – Riverside County Open Data** (`portal-data-countyofriverside-us`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Riverside County Open Data – Riverside County Open Data |
| **RODBUK AGH University of Krakow** (`portal-agh-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK AGH University of Krakow |
| **RODBUK Cracow Open Research Data Repository** (`portal-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK Cracow Open Research Data Repository |
| **RODBUK Cracow University of Technology** (`portal-pk-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK Cracow University of Technology |
| **RODBUK Jagiellonian University** (`portal-uj-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK Jagiellonian University |
| **RODBUK Krakow University of Economics** (`portal-uek-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK Krakow University of Economics |
| **RODBUK University of Physical Education in Krakow** (`portal-akf-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK University of Physical Education in Krakow |
| **RODBUK University of the National Education Commission** (`portal-uken-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK University of the National Education Commission |
| **RODBUK University of Wrocław** (`portal-uwr-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — RODBUK University of Wrocław |
| **Roiet Open Data Portal** (`portal-roiet-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Roiet Open Data Portal |
| **Roma Capitale Open Data Catalog** (`portal-dati-comune-roma-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Roma Capitale Open Data Catalog |
| **Roseville Open Data** (`portal-data-roseville-ca-us`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Roseville Open Data |
| **Roumois Seine Open Data** (`portal-opendata-roumoiseine-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Roumois Seine Open Data |
| **RSU Dataverse** (`portal-dataverse-rsu-lv`) | `datasets.search` | Check the license on each dataset before reuse. — RSU Dataverse |
| **Runder Tisch GIS Open Data Portal** (`portal-katalog-rundertischgis-de`) | `datasets.search` | Check the license on each dataset before reuse. — Runder Tisch GIS Open Data Portal |
| **Région académique Hauts-de-France catalog** (`portal-data-hauts-de-france-education-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Région académique Hauts-de-France catalog |
| **Région académique Normandie Open Data** (`portal-data-normandie-education-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Région académique Normandie Open Data |
| **Région académique Occitanie Open Data** (`portal-data-occitanie-education-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Région académique Occitanie Open Data |
| **Région Centre-Val de Loire Open data portal** (`portal-data-centrevaldeloire-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Région Centre-Val de Loire Open data portal |
| **Sa Kaeo Local Government Open Data Portal** (`portal-sakaeo-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Sa Kaeo Local Government Open Data Portal |
| **Sa Kaeo Provincial Open Data Portal** (`portal-sakaeo-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sa Kaeo Provincial Open Data Portal |
| **Saemes Open data portal** (`portal-opendata-saemes-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saemes Open data portal |
| **SAEOSS** (`portal-saeoss-sansa-org-za`) | `datasets.search` | Check the license on each dataset before reuse. — SAEOSS |
| **Sagamihara City Open Data Portal** (`portal-opendata-city-sagamihara-kanagawa-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Sagamihara City Open Data Portal |
| **Saint-Louis Agglomération** (`portal-saint-louis-agglo-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saint-Louis Agglomération |
| **Saint-Malo Agglo** (`portal-data-stmalo-agglomeration-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saint-Malo Agglo |
| **Saint-Maur** (`portal-data-saint-maur-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saint-Maur |
| **Saint-Nazaire Agglo - Open Data** (`portal-data-saintnazaireagglo-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Saint-Nazaire Agglo - Open Data |
| **Saint-Nazaire Agglo - Open Data catalog** (`portal-data-agglo-carene-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saint-Nazaire Agglo - Open Data catalog |
| **Sakarya Metropolitan Municipality's Open Data Portal** (`portal-veri-sakarya-bel-tr`) | `datasets.search` | Check the license on each dataset before reuse. — Sakarya Metropolitan Municipality's Open Data Portal |
| **Sakon Nakhon Provincial Open Data Portal** (`portal-sakonnakhon-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sakon Nakhon Provincial Open Data Portal |
| **Samut Prakan Local Government Open Data Portal** (`portal-samutprakan-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Samut Prakan Local Government Open Data Portal |
| **Samut Prakan Provincial Open Data Portal** (`portal-samutprakan-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Samut Prakan Provincial Open Data Portal |
| **Samut Sakhon Provincial Open Data Portal** (`portal-samutsakhon-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Samut Sakhon Provincial Open Data Portal |
| **Samut Songkhram Provincial Open Data Portal** (`portal-samutsongkhram-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Samut Songkhram Provincial Open Data Portal |
| **San Diego County Data Portal** (`portal-data-sandiegocounty-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Diego County Data Portal |
| **San Francisco Open Data Portal** (`portal-data-sf-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Francisco Open Data Portal |
| **San Joaquin County Open Data** (`portal-opendata-sjgov-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Joaquin County Open Data |
| **San Jose Open Data Portal** (`portal-data-sanjoseca-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Jose Open Data Portal |
| **San Mateo County Data Catalog** (`portal-datahub-smcgov-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Mateo County Data Catalog |
| **San Mateo County, Ca Open Data** (`portal-data-smcgov-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Mateo County, Ca Open Data |
| **San Mateo Performance Dashboards** (`portal-performance-smcgov-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — San Mateo Performance Dashboards |
| **Sano Dataverse Repository** (`portal-sano-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — Sano Dataverse Repository |
| **Santa Monica Open Data** (`portal-data-santamonica-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Santa Monica Open Data |
| **Santa Monica Sustainable City Plan** (`portal-data-sustainablesm-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Santa Monica Sustainable City Plan |
| **SAPIENZA Open DATA** (`portal-dataverse-uniroma1-it`) | `datasets.search` | Check the license on each dataset before reuse. — SAPIENZA Open DATA |
| **Saraburi Local Government Open Data Portal** (`portal-saraburi-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saraburi Local Government Open Data Portal |
| **Saraburi Provincial Open Data Portal** (`portal-saraburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Saraburi Provincial Open Data Portal |
| **Satu Data Aceh Utara** (`portal-satudata-acehutara-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Aceh Utara |
| **Satu Data Balikpapan** (`portal-data-balikpapan-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Balikpapan |
| **Satu Data DPD RI** (`portal-satudata-dpd-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data DPD RI |
| **Satu Data Kabupaten Kaur** (`portal-datasets-kaurkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Kaur |
| **Satu Data Kabupaten Konawe** (`portal-satudata-konawekab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Konawe |
| **Satu Data Kabupaten Konawe Utara** (`portal-satudata-konaweutarakab-com`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Konawe Utara |
| **Satu Data Kabupaten Langkat** (`portal-satudata-langkatkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Langkat |
| **Satu Data Kabupaten Manggarai** (`portal-data-manggaraikab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Manggarai |
| **SATU DATA KABUPATEN PACITAN** (`portal-opendata-pacitankab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SATU DATA KABUPATEN PACITAN |
| **Satu Data Kabupaten Pasaman** (`portal-data-pasamankab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Pasaman |
| **Satu Data Kabupaten Penukal Abab Lematang Ilir** (`portal-satudata-palikab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kabupaten Penukal Abab Lematang Ilir |
| **Satu Data Kabupaten Rejang Lebong** (`portal-satudata-rejanglebongkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Rejang Lebong |
| **Satu Data Kabupaten Seluma** (`portal-sdi-selumakab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Seluma |
| **Satu Data Kabupaten Sintang** (`portal-data-sintang-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kabupaten Sintang |
| **Satu Data Kabupaten Tanjung Jabung Barat** (`portal-data-tanjabbarkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kabupaten Tanjung Jabung Barat |
| **Satu Data Kabupaten Toba** (`portal-data-tobakab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kabupaten Toba |
| **Satu Data Kapuas** (`portal-satudata-kapuaskab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kapuas |
| **Satu Data Katingan** (`portal-sdi-katingankab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Katingan |
| **Satu Data Kota Gorontalo** (`portal-katalog-data-gorontalokota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kota Gorontalo |
| **Satu Data Kota Kendari** (`portal-satudata-kendarikota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kota Kendari |
| **Satu Data Kota Lhokseumawe** (`portal-data-lhokseumawekota-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Kota Lhokseumawe |
| **Satu Data Kota Malang** (`portal-data-malangkota-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kota Malang |
| **Satu Data Kota Palu** (`portal-sdi-palukota-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kota Palu |
| **Satu Data Kota Sawahlunto** (`portal-data-sawahluntokota-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Kota Sawahlunto |
| **Satu Data Landak** (`portal-satudata-landakkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Landak |
| **Satu Data Lebong** (`portal-data-lebongkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Lebong |
| **Satu Data Mempawah** (`portal-satudata-mempawahkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Mempawah |
| **Satu Data OIKN** (`portal-satudata-ikn-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data OIKN |
| **Satu Data OKU Timur** (`portal-satudata-okutimurkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data OKU Timur |
| **Satu Data Palembang** (`portal-satudata-palembang-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Palembang |
| **Satu Data Pariwisata** (`portal-katalogdata-kemenpar-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Pariwisata |
| **Satu Data Penajam Paser Utara** (`portal-opendata-penajamkab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Satu Data Penajam Paser Utara |
| **Satu Data portal for Probolinggo Regency** (`portal-satudata-probolinggokab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data portal for Probolinggo Regency |
| **Satu Data Solok Kabupaten** (`portal-satudata-solokkab-go-id`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satu Data Solok Kabupaten |
| **SATUDATA Halmahera Utara** (`portal-data-halmaherautarakab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — SATUDATA Halmahera Utara |
| **Satun Provincial Open Data Portal** (`portal-satun-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Satun Provincial Open Data Portal |
| **Savigny-le-Temple** (`portal-savignyletemple-grandparissud-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Savigny-le-Temple |
| **SCAYLE Open Data** (`portal-open-scayle-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SCAYLE Open Data |
| **Science Hub Plasma Research Data Repository** (`portal-rdpcidat-rub-de`) | `datasets.search` | Check the license on each dataset before reuse. — Science Hub Plasma Research Data Repository |
| **SciencesPo Scientific data repository** (`portal-data-sciencespo-fr`) | `datasets.search` | Check the license on each dataset before reuse. — SciencesPo Scientific data repository |
| **SCODA Open Data Portal** (`portal-ckan-scoda-co-za`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SCODA Open Data Portal |
| **Scottish Health and Social Care Open Data** (`portal-www-opendata-nhs-scot`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Scottish Health and Social Care Open Data |
| **SEDIF Open Data** (`portal-sedif-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SEDIF Open Data |
| **Senckenberg (meta) data catalog** (`portal-dataportal-senckenberg-de`) | `datasets.search` | Check the license on each dataset before reuse. — Senckenberg (meta) data catalog |
| **Sendai Data Dashboard** (`portal-data-city-sendai-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sendai Data Dashboard |
| **SEP Tucumán Data Catalog** (`portal-sep-tucuman-gob-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SEP Tucumán Data Catalog |
| **Si Sa Ket Provincial Open Data Portal** (`portal-sisaket-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Si Sa Ket Provincial Open Data Portal |
| **SIAN Open Data** (`portal-dati-sian-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SIAN Open Data |
| **Sing Buri Provincial Open Data Portal** (`portal-singburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sing Buri Provincial Open Data Portal |
| **SINTETIC Project Data Catalog** (`portal-catalog-sintetic-iit-cnr-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SINTETIC Project Data Catalog |
| **SIP4D-CKAN** (`portal-catalog-bosai-go-jp`) | `datasets.search` | Check the license on each dataset before reuse. — SIP4D-CKAN |
| **SISSA Open Data (Scuola Internazionale Superiore di Studi Avanzati)** (`portal-opendata-sissa-it`) | `datasets.search` | Check the license on each dataset before reuse. — SISSA Open Data (Scuola Internazionale Superiore di Studi Avanzati) |
| **Situs Resmi Satu Data Ogan Komering Ilir** (`portal-data-kaboki-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Situs Resmi Satu Data Ogan Komering Ilir |
| **Skeena Salmon Data Catalogue** (`portal-data-skeenasalmon-info`) | `datasets.search` | Check the license on each dataset before reuse. — Skeena Salmon Data Catalogue |
| **Smart City Open Data Portal Landkreis Hameln-Pyrmont** (`portal-opendata-hameln-pyrmont-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Smart City Open Data Portal Landkreis Hameln-Pyrmont |
| **SNCF Open Data catalog** (`portal-ressources-data-sncf-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SNCF Open Data catalog |
| **SNCF Open data portal** (`portal-data-sncf-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SNCF Open data portal |
| **Sobre Dados Abertos IFMG** (`portal-dadosabertos-ifmg-edu-br`) | `datasets.search` | Check the license on each dataset before reuse. — Sobre Dados Abertos IFMG |
| **Socrata open-data portals** (`socrata`) | `records.query`, `datasets.search` | Dataset-specific licenses; Socrata API terms apply — Socrata portal publisher |
| **Somerville, Ma Open Data** (`portal-data-somervillema-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Somerville, Ma Open Data |
| **Songkhla Local Government Open Data Portal** (`portal-songkhla-local-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Songkhla Local Government Open Data Portal |
| **Songkhla Provincial Open Data Portal** (`portal-songkhla-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Songkhla Provincial Open Data Portal |
| **SOREGIES OpenData catalog** (`portal-opendata-soregies-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SOREGIES OpenData catalog |
| **South Australian Government Data Directory** (`portal-data-sa-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — South Australian Government Data Directory |
| **SP Electricity North West Open Data Portal** (`portal-electricitynorthwest-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — SP Electricity North West Open Data Portal |
| **SP Energy Networks Open Data** (`portal-spenergynetworks-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — SP Energy Networks Open Data |
| **Spatial Hub The Source of Scottish Local Government Spatial Data** (`portal-data-spatialhub-scot`) | `datasets.search` | Check the license on each dataset before reuse. — Spatial Hub The Source of Scottish Local Government Spatial Data |
| **Sport Education (SGSocialGouv OpenDataSoft)** (`portal-sport-education-sgsocialgouv-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sport Education (SGSocialGouv OpenDataSoft) |
| **Springfield Open Data** (`portal-springfield-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Springfield Open Data |
| **Sprout Open Content Agriculture Platform** (`portal-db-sproutopencontent-com`) | `datasets.search` | Check the license on each dataset before reuse. — Sprout Open Content Agriculture Platform |
| **SRD Énergies Open Data** (`portal-opendata-srd-energies-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — SRD Énergies Open Data |
| **SSEN Data Portal** (`portal-data-api-ssen-co-uk`) | `datasets.search` | Check the license on each dataset before reuse. — SSEN Data Portal |
| **SSEN Transmission Open Data Portal** (`portal-ssentransmission-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — SSEN Transmission Open Data Portal |
| **STAC catalogs** (`stac`) | `collections.list`, `collections.get` | Catalog and collection licenses vary — STAC catalog publisher |
| **Stadt Zürich Open Data** (`portal-data-stadt-zuerich-ch`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Stadt Zürich Open Data |
| **State of Alaska Financial Reporting** (`portal-stateofalaska-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — State of Alaska Financial Reporting |
| **State of Hawaii Department of Transportation** (`portal-highways-hidot-hawaii-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — State of Hawaii Department of Transportation |
| **State of Missouri Open data portal** (`portal-data-mo-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — State of Missouri Open data portal |
| **Statens vegvesen dataportal** (`portal-dataut-vegvesen-no`) | `datasets.search` | Check the license on each dataset before reuse. — Statens vegvesen dataportal |
| **Statistik Kabupaten Kepulauan Meranti** (`portal-statistik-merantikab-go-id`) | `datasets.search` | Check the license on each dataset before reuse. — Statistik Kabupaten Kepulauan Meranti |
| **Stella CKAN** (`portal-ckan-stella-pss-greensupplychain-eu`) | `datasets.search` | Check the license on each dataset before reuse. — Stella CKAN |
| **Strasbourg Open Data** (`portal-data-strasbourg-eu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Strasbourg Open Data |
| **Stutsman County Open Finance** (`portal-stutsman-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Stutsman County Open Finance |
| **Sugar Land Insights** (`portal-data-sugarlandtx-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sugar Land Insights |
| **Sukhothai Local Government Open Data Portal** (`portal-sukhothai-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Sukhothai Local Government Open Data Portal |
| **Sukhothai Provincial Open Data Portal** (`portal-sukhothai-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sukhothai Provincial Open Data Portal |
| **SUNDANSE Data Catalogue** (`portal-danube-data-eu`) | `datasets.search` | Check the license on each dataset before reuse. — SUNDANSE Data Catalogue |
| **Suphan Buri Local Government Open Data Portal** (`portal-suphanburi-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Suphan Buri Local Government Open Data Portal |
| **Suphan Buri Provincial Open Data Portal** (`portal-suphanburi-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Suphan Buri Provincial Open Data Portal |
| **Surat Thani Local Government Open Data Portal** (`portal-suratthani-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Surat Thani Local Government Open Data Portal |
| **Surat Thani Provincial Open Data Portal** (`portal-suratthani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Surat Thani Provincial Open Data Portal |
| **Surin Provincial Open Data Portal** (`portal-surin-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Surin Provincial Open Data Portal |
| **Svenska kraftnät Data Service** (`portal-data-svk-se`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Svenska kraftnät Data Service |
| **Swedish Traffic Data Portal** (`portal-trafficdata-se`) | `datasets.search` | Check the license on each dataset before reuse. — Swedish Traffic Data Portal |
| **Swiss Open Government Data Portal** (`portal-ckan-opendata-swiss`) | `datasets.search` | Check the license on each dataset before reuse. — Swiss Open Government Data Portal |
| **Syke Metadata Portal** (`portal-ckan-ymparisto-fi`) | `datasets.search` | Check the license on each dataset before reuse. — Syke Metadata Portal |
| **Sytenko Institute Scientific Data Archive** (`portal-dataverse-sytenko-org-ua`) | `datasets.search` | Check the license on each dataset before reuse. — Sytenko Institute Scientific Data Archive |
| **Sèvres - Open data** (`portal-data-sevres-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Sèvres - Open data |
| **TACC DSO Data Discovery** (`portal-ckan-tacc-utexas-edu`) | `datasets.search` | Check the license on each dataset before reuse. — TACC DSO Data Discovery |
| **Tak Provincial Open Data Portal** (`portal-tak-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Tak Provincial Open Data Portal |
| **Tarn et Garonne Open Data** (`portal-data-82amenagement-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Tarn et Garonne Open Data |
| **TAT Data Catalog** (`portal-datacatalog-tat-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TAT Data Catalog |
| **TCEGO - Dados Abertos** (`portal-dadosabertos-tce-go-gov-br`) | `datasets.search` | Check the license on each dataset before reuse. — TCEGO - Dados Abertos |
| **TCELS Data Catalog** (`portal-data-tcels-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — TCELS Data Catalog |
| **TData - Turismo Open Data UA** (`portal-tdata-dlsi-ua-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TData - Turismo Open Data UA |
| **TDH Health Data** (`portal-healthdata-tn-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TDH Health Data |
| **Territoire d'énergie Loire-Atlantique - Open Data** (`portal-data-te44-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Territoire d'énergie Loire-Atlantique - Open Data |
| **Texas Open Data Portal** (`portal-data-texas-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Texas Open Data Portal |
| **Thai Health Promotion Foundation Open Data Portal** (`portal-data-thaihealth-or-th`) | `datasets.search` | Check the license on each dataset before reuse. — Thai Health Promotion Foundation Open Data Portal |
| **Thammasat University Library Data** (`portal-data-library-tu-ac-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Thammasat University Library Data |
| **The Canadian Integrated Ocean Observing System (CIOOS) data catalog** (`portal-catalogue-cioosatlantic-ca`) | `datasets.search` | Check the license on each dataset before reuse. — The Canadian Integrated Ocean Observing System (CIOOS) data catalog |
| **The Data Center Open Data** (`portal-data-datacenterresearch-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — The Data Center Open Data |
| **The Digital Twin of Romania's Coastal Zone** (`portal-digitwin-geoecomar-ro`) | `datasets.search` | Check the license on each dataset before reuse. — The Digital Twin of Romania's Coastal Zone |
| **The EIDF Data Catalogue** (`portal-catalogue-eidf-ac-uk`) | `datasets.search` | Check the license on each dataset before reuse. — The EIDF Data Catalogue |
| **The Global Water Pathogens Project (GWPP) Open Data Portal** (`portal-data-waterpathogens-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — The Global Water Pathogens Project (GWPP) Open Data Portal |
| **The Henryk Niewodniczański Institute of Nuclear Physics Polish Academy of Sciences** (`portal-ifj-rodbuk-pl`) | `datasets.search` | Check the license on each dataset before reuse. — The Henryk Niewodniczański Institute of Nuclear Physics Polish Academy of Sciences |
| **The Nansen Center Open Data Portal** (`portal-catalog-intaros-nersc-no`) | `datasets.search` | Check the license on each dataset before reuse. — The Nansen Center Open Data Portal |
| **The National Public Data Portal of Hungary** (`portal-kozadatportal-hu`) | `datasets.search` | Check the license on each dataset before reuse. — The National Public Data Portal of Hungary |
| **The Public Knowledge Workshop Data Portal** (`portal-opendata-hasadna-org-il`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — The Public Knowledge Workshop Data Portal |
| **THFDA Data Catalog** (`portal-catalog-fda-moph-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — THFDA Data Catalog |
| **TISS CETE Data Archive** (`portal-archive-cete-tiss-ac-in`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TISS CETE Data Archive |
| **TNE 25 Doubs** (`portal-tne25-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TNE 25 Doubs |
| **TNE 34** (`portal-tne34-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TNE 34 |
| **Tokyo Open Data** (`portal-catalog-data-metro-tokyo-lg-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Tokyo Open Data |
| **Tolletatens åpne data** (`portal-data-toll-no`) | `datasets.search` | Check the license on each dataset before reuse. — Tolletatens åpne data |
| **Toronto and Region Conservation Authority (TRCA) open data** (`portal-data-trca-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Toronto and Region Conservation Authority (TRCA) open data |
| **Tours Métropole Val de Loire Open data portal** (`portal-data-tours-metropole-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Tours Métropole Val de Loire Open data portal |
| **Town of Dedham Open Finance** (`portal-dedhamma-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Town of Dedham Open Finance |
| **Town of Mount Pleasant Open Data** (`portal-data-tompsc-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Town of Mount Pleasant Open Data |
| **Town of Parker Open Data** (`portal-parkeronline-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Town of Parker Open Data |
| **Toyama City Open Data Portal** (`portal-opdt-city-toyama-lg-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Toyama City Open Data Portal |
| **Traffic Data Catalogue** (`portal-catalog-digitraffic-fi`) | `datasets.search` | Check the license on each dataset before reuse. — Traffic Data Catalogue |
| **Trang Provincial Open Data Portal** (`portal-trang-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Trang Provincial Open Data Portal |
| **Transparence Santé** (`portal-transparence-sante-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transparence Santé |
| **Transparent Richmond** (`portal-www-transparentrichmond-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transparent Richmond |
| **Transparenzportal der Stadt Karlsruhe** (`portal-transparenz-karlsruhe-de`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transparenzportal der Stadt Karlsruhe |
| **Transparenzportal Hamburg** (`portal-suche-transparenz-hamburg-de`) | `datasets.search` | Check the license on each dataset before reuse. — Transparenzportal Hamburg |
| **Transparência catalog** (`portal-transparencia-sns-gov-pt`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transparência catalog |
| **Transport by OpenDataSoft** (`portal-transport-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transport by OpenDataSoft |
| **Transport Data Commons** (`portal-ckan-transport-data-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transport Data Commons |
| **Transport for NSW Open Data Hub** (`portal-opendata-transport-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transport for NSW Open Data Hub |
| **Transport Victoria Open Data Portal** (`portal-opendata-transport-vic-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transport Victoria Open Data Portal |
| **Transportation accounting system. MOT Data Catalog** (`portal-datagov-mot-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Transportation accounting system. MOT Data Catalog |
| **Trat Provincial Open Data Portal** (`portal-trat-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Trat Provincial Open Data Portal |
| **Trentino Open Data Portal** (`portal-dati-trentino-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Trentino Open Data Portal |
| **TSRI Data Catalog** (`portal-data-tsri-or-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — TSRI Data Catalog |
| **Tthe Social Security Office Accounting System (Thailand)** (`portal-catalog-sso-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Tthe Social Security Office Accounting System (Thailand) |
| **TUDOdata** (`portal-data-tu-dortmund-de`) | `datasets.search` | Check the license on each dataset before reuse. — TUDOdata |
| **TUL Open Research Data Repository** (`portal-rdb-p-lodz-pl`) | `datasets.search` | Check the license on each dataset before reuse. — TUL Open Research Data Repository |
| **Turks and Caicos Data Portal** (`portal-dataportal-gov-tc`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Turks and Caicos Data Portal |
| **Tuzla municipality Open Data Portal** (`portal-veri-tuzla-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Tuzla municipality Open Data Portal |
| **Twisto Open data portal** (`portal-data-twisto-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Twisto Open data portal |
| **Ubon Ratchathani Local Government Open Data Portal** (`portal-ubonratchathani-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Ubon Ratchathani Local Government Open Data Portal |
| **Ubon Ratchathani Provincial Open Data Portal** (`portal-ubonratchathani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ubon Ratchathani Provincial Open Data Portal |
| **UC Berkeley Library Dataverse** (`portal-datasets-lib-berkeley-edu`) | `datasets.search` | Check the license on each dataset before reuse. — UC Berkeley Library Dataverse |
| **UCLA Dataverse** (`portal-dataverse-ucla-edu`) | `datasets.search` | Check the license on each dataset before reuse. — UCLA Dataverse |
| **UD Dataverse** (`portal-dataverse-udel-edu`) | `datasets.search` | Check the license on each dataset before reuse. — UD Dataverse |
| **Udon Thani Provincial Open Data Portal** (`portal-udonthani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Udon Thani Provincial Open Data Portal |
| **UFRN IPP Open Data** (`portal-ckan-ipp-ufrn-br`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — UFRN IPP Open Data |
| **UK Open data portal** (`portal-ckan-publishing-service-gov-uk`) | `datasets.search` | Check the license on each dataset before reuse. — UK Open data portal |
| **UK Power Networks Open Data Portal** (`portal-ukpowernetworks-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — UK Power Networks Open Data Portal |
| **ULiège Open Data Repository** (`portal-dataverse-uliege-be`) | `datasets.search` | Check the license on each dataset before reuse. — ULiège Open Data Repository |
| **UNB Libraries Dataverse** (`portal-dataverse-lib-unb-ca`) | `datasets.search` | Check the license on each dataset before reuse. — UNB Libraries Dataverse |
| **UNCKAN - Universidad Nacional de Córdoba** (`portal-datosabiertos-unc-edu-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — UNCKAN - Universidad Nacional de Córdoba |
| **Understanding Gulf Ocean Systems Data Catalog** (`portal-ugos-info`) | `datasets.search` | Check the license on each dataset before reuse. — Understanding Gulf Ocean Systems Data Catalog |
| **UNESCO DataHub** (`portal-data-unesco-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — UNESCO DataHub |
| **UniBo Data Catalog** (`portal-dati-unibo-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — UniBo Data Catalog |
| **UNIMAS Data for Research** (`portal-data4research-unimas-my`) | `datasets.search` | Check the license on each dataset before reuse. — UNIMAS Data for Research |
| **Unione dei Comuni Valle del Savio Data catalog** (`portal-dati-unionevallesavio-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Unione dei Comuni Valle del Savio Data catalog |
| **UniSalento Datalab Open Data** (`portal-opendata-datalab-unisalento-it`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — UniSalento Datalab Open Data |
| **UNISIMON Dataverse** (`portal-dataverse-unisimon-edu-co`) | `datasets.search` | Check the license on each dataset before reuse. — UNISIMON Dataverse |
| **Universidad de Extremadura open data** (`portal-opendata-unex-es`) | `datasets.search` | Check the license on each dataset before reuse. — Universidad de Extremadura open data |
| **Universidad Icesi Dataverse** (`portal-opendata-icesi-edu-co`) | `datasets.search` | Check the license on each dataset before reuse. — Universidad Icesi Dataverse |
| **Universitat de Girona Open Data Portal** (`portal-odata-udg-edu`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Universitat de Girona Open Data Portal |
| **Universiti Malaya Research Data Repository** (`portal-researchdata-um-edu-my`) | `datasets.search` | Check the license on each dataset before reuse. — Universiti Malaya Research Data Repository |
| **University of Debrecen Data Repository** (`portal-adattar-unideb-hu`) | `datasets.search` | Check the license on each dataset before reuse. — University of Debrecen Data Repository |
| **University of the Philippines Dataverse** (`portal-dataverse-up-edu-ph`) | `datasets.search` | Check the license on each dataset before reuse. — University of the Philippines Dataverse |
| **Università Ca’ Foscari Venezia Datarepository** (`portal-datarepository-unive-it`) | `datasets.search` | Check the license on each dataset before reuse. — Università Ca’ Foscari Venezia Datarepository |
| **Università degli Studi di Milano** (`portal-dataverse-unimi-it`) | `datasets.search` | Check the license on each dataset before reuse. — Università degli Studi di Milano |
| **Università di Torino Dataverse** (`portal-dataverse-hpc4ai-unito-it`) | `datasets.search` | Check the license on each dataset before reuse. — Università di Torino Dataverse |
| **Universitätsstadt Rostock Open Data Portal** (`portal-www-opendata-hro-de`) | `datasets.search` | Check the license on each dataset before reuse. — Universitätsstadt Rostock Open Data Portal |
| **Unédic Open data portal** (`portal-data-unedic-org`) | `datasets.search` | Check the license on each dataset before reuse. — Unédic Open data portal |
| **Upplands Väsby kommun - Öppen dataportal** (`portal-opendata-upplandsvasby-se`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Upplands Väsby kommun - Öppen dataportal |
| **Uređena Zemlja CKAN Catalog** (`portal-catalog-uredjenazemlja-hr`) | `datasets.search` | Check the license on each dataset before reuse. — Uređena Zemlja CKAN Catalog |
| **USAC – Data Hub** (`portal-datahub-usac-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — USAC – Data Hub |
| **USC Dataverse** (`portal-dataverse-carc-usc-edu`) | `datasets.search` | Check the license on each dataset before reuse. — USC Dataverse |
| **User Club Opendatasoft Data Catalog** (`portal-userclub-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — User Club Opendatasoft Data Catalog |
| **Usina Popular y Municipal de Tandil S.E.M.** (`portal-datos-usinatandil-com-ar`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Usina Popular y Municipal de Tandil S.E.M. |
| **Uthai Thani Provincial Open Data Portal** (`portal-uthaithani-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Uthai Thani Provincial Open Data Portal |
| **Utsunomiya city Open Data Portal** (`portal-catalog-city-utsunomiya-tochigi-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Utsunomiya city Open Data Portal |
| **Uttaradit Local Government Open Data Portal** (`portal-uttaradit-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Uttaradit Local Government Open Data Portal |
| **Uttaradit Provincial Open Data Portal** (`portal-uttaradit-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Uttaradit Provincial Open Data Portal |
| **Val-de-Cher-Controis catalog** (`portal-data-val2c-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Val-de-Cher-Controis catalog |
| **Valencia City Council Open Data Portal** (`portal-opendata-vlci-valencia-es`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Valencia City Council Open Data Portal |
| **Valenciennes Métropole Open Data** (`portal-valenciennesmetro-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Valenciennes Métropole Open Data |
| **Vermont Open Data Portal** (`portal-data-vermont-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Vermont Open Data Portal |
| **VIA Data** (`portal-vital-healthdata-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — VIA Data |
| **Victoria open data platform** (`portal-discover-data-vic-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Victoria open data platform |
| **Ville d'Avray** (`portal-villedavray-seineouest-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville d'Avray |
| **Ville d'Evry-Courcouronnes Open data portal** (`portal-data-evrycourcouronnes-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville d'Evry-Courcouronnes Open data portal |
| **Ville de Bondoufle catalog** (`portal-data-ville-bondoufle-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Ville de Bondoufle catalog |
| **Ville de Cachan Open data portal** (`portal-cachan-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Cachan Open data portal |
| **Ville de Cannes Open data portal** (`portal-data-cannes-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Cannes Open data portal |
| **Ville de Meudon catalog** (`portal-data-meudon-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Meudon catalog |
| **Ville de Montréal Open Data** (`portal-donnees-montreal-ca`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Montréal Open Data |
| **Ville de Vert-Saint-Denis - Grand Paris Sud** (`portal-data-vert-saint-denis-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Vert-Saint-Denis - Grand Paris Sud |
| **Ville de Vert-Saint-Denis catalog** (`portal-opendata-vert-saint-denis-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville de Vert-Saint-Denis catalog |
| **Ville-d'avray catalog** (`portal-data-villedavray-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Ville-d'avray catalog |
| **Virginia Tech Transportation Institute Dataverse** (`portal-dataverse-vtti-vt-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Virginia Tech Transportation Institute Dataverse |
| **Visit Greece Back Office GIS** (`portal-backoffice-gis-visitgreece-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Visit Greece Back Office GIS |
| **Waar is mijn stemlokaal dataportaal** (`portal-data-waarismijnstemlokaal-nl`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Waar is mijn stemlokaal dataportaal |
| **Waketech Analytics OpenDataSoft Catalog** (`portal-waketechanalytics-opendatasoft-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Waketech Analytics OpenDataSoft Catalog |
| **Washington State Open Data Portal** (`portal-data-wa-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Washington State Open Data Portal |
| **Washoe County Open Finance** (`portal-washoe-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Washoe County Open Finance |
| **Water Point Data Exchange** (`portal-data-waterpointdata-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Water Point Data Exchange |
| **WCAD Open Data** (`portal-data-wcad-org`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — WCAD Open Data |
| **Webstat** (`portal-webstat-banque-france-fr`) | `datasets.search` | Check the license on each dataset before reuse. — Webstat |
| **West of England Combined Authority Open Data Portal** (`portal-opendata-westofengland-ca-gov-uk`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — West of England Combined Authority Open Data Portal |
| **Western Parkland Councils Open Data Portal** (`portal-data-wpcouncils-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Western Parkland Councils Open Data Portal |
| **Whitiwhiti Ora Land Use Opportunities** (`portal-landuseopportunities-nz`) | `datasets.search` | Check the license on each dataset before reuse. — Whitiwhiti Ora Land Use Opportunities |
| **Wicomico County Open Expenditures** (`portal-wicomicocountymd-data-socrata-com`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Wicomico County Open Expenditures |
| **WIFIRE Commons Data Catalog** (`portal-wifire-data-sdsc-edu`) | `datasets.search` | Check the license on each dataset before reuse. — WIFIRE Commons Data Catalog |
| **Winchester VA** (`portal-opendata-winchesterva-gov`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Winchester VA |
| **Wollondilly Shire Council Open Data Portal** (`portal-data-wollondilly-nsw-gov-au`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Wollondilly Shire Council Open Data Portal |
| **World Bank Group Open Data Portal** (`portal-energydata-info`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — World Bank Group Open Data Portal |
| **World Resources Institute Data Catalog** (`portal-datasets-wri-org`) | `datasets.search` | Check the license on each dataset before reuse. — World Resources Institute Data Catalog |
| **WTO Data Portal** (`portal-data-wto-org`) | `datasets.search` | Check the license on each dataset before reuse. — WTO Data Portal |
| **Wyoming Data Repository** (`portal-dataverse-arcc-uwyo-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Wyoming Data Repository |
| **Yala Local Government Open Data Portal** (`portal-yala-local-gdcatalog-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — Yala Local Government Open Data Portal |
| **Yala Provincial Open Data Portal** (`portal-yala-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Yala Provincial Open Data Portal |
| **Yale Dataverse** (`portal-dataverse-yale-edu`) | `datasets.search` | Check the license on each dataset before reuse. — Yale Dataverse |
| **Yamanashi Data Platform Catalog** (`portal-catalog-dataplatform-yamanashi-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Yamanashi Data Platform Catalog |
| **Yasothon Provincial Open Data Portal** (`portal-yasothon-gdcatalog-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Yasothon Provincial Open Data Portal |
| **YODA - Your Open DAta** (`portal-portal-yoda-dit-upm-es`) | `datasets.search` | Check the license on each dataset before reuse. — YODA - Your Open DAta |
| **Yokohama City Open Data Portal** (`portal-data-city-yokohama-lg-jp`) | `datasets.search` | Check the license on each dataset before reuse. — Yokohama City Open Data Portal |
| **York Open Data** (`portal-data-yorkopendata-org`) | `datasets.search` | Check the license on each dataset before reuse. — York Open Data |
| **ZBW Journal Data Archive** (`portal-journaldata-zbw-eu`) | `datasets.search` | Check the license on each dataset before reuse. — ZBW Journal Data Archive |
| **Çanakkale Belediyesi Open Data Platform** (`portal-acikveri-canakkale-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Çanakkale Belediyesi Open Data Platform |
| **État (France) Open data portal** (`portal-www-projets-environnement-gouv-fr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — État (France) Open data portal |
| **Évreux Portes de Normandie** (`portal-epn-agglo-opendatasoft-com`) | `datasets.search` | Check the license on each dataset before reuse. — Évreux Portes de Normandie |
| **Üsküdar Belediyesi Açık Veri Platformu** (`portal-acikveri-uskudar-bel-tr`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Üsküdar Belediyesi Açık Veri Platformu |
| **Γεωγραφικό Σύστημα Πληροφοριών Δυτικής Μακεδονίας** (`portal-geodm-gr`) | `datasets.search` | Check the license on each dataset before reuse. — Γεωγραφικό Σύστημα Πληροφοριών Δυτικής Μακεδονίας |
| **Геопортал Приморского края «Сихотэ-Алинь»** (`portal-sihote-alin-ru`) | `datasets.search` | Check the license on each dataset before reuse. — Геопортал Приморского края «Сихотэ-Алинь» |
| **Данните на София** (`portal-urbandata-sofia-bg`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Данните на София |
| **Данные НКО** (`portal-ngodata-ru`) | `datasets.search` | Check the license on each dataset before reuse. — Данные НКО |
| **Місцевий портал відкритих даних Мукачівської міської ради** (`portal-data-mukachevo-rada-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Місцевий портал відкритих даних Мукачівської міської ради |
| **Портал відкритих даних** (`portal-data-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних |
| **Портал відкритих даних Білоцерківської міської ради** (`portal-opendata-bc-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних Білоцерківської міської ради |
| **Портал відкритих даних Луцької міської ради** (`portal-data-lutskrada-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних Луцької міської ради |
| **Портал відкритих даних Менської міської ради Чернігівської області** (`portal-data-menarada-gov-ua`) | `datasets.search` | Check the license on each dataset before reuse. — Портал відкритих даних Менської міської ради Чернігівської області |
| **Портал відкритих даних міста Коломия** (`portal-dani-kolrada-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних міста Коломия |
| **Портал відкритих даних Славутської міської ради** (`portal-opendata-slavuta-mvk-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних Славутської міської ради |
| **Портал відкритих даних Ужгородської міської ради** (`portal-data-rada-uzhgorod-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал відкритих даних Ужгородської міської ради |
| **Портал даних Києва** (`portal-data-kyivcity-gov-ua`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — Портал даних Києва |
| **Репозиторий НЦСЭД** (`portal-repository-dataera-ru`) | `datasets.search` | Check the license on each dataset before reuse. — Репозиторий НЦСЭД |
| **กรมเชื้อเพลิงธรรมชาติ (Department of Mineral Fuels)** (`portal-catalog-dmf-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — กรมเชื้อเพลิงธรรมชาติ (Department of Mineral Fuels) |
| **ระบบบัญชีข้อมูลสำนักงาน กปร.** (`portal-catalog-rdpb-go-th`) | `datasets.search` | Check the license on each dataset before reuse. — ระบบบัญชีข้อมูลสำนักงาน กปร. |
| **ระบบบัญชีข้อมูลสำนักงานปลัดกระทรวงการคลัง (Ministry of Finance Data Catalog)** (`portal-catalog-mof-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ระบบบัญชีข้อมูลสำนักงานปลัดกระทรวงการคลัง (Ministry of Finance Data Catalog) |
| **ศูนย์เทคโนโลยีสารสนเทศและการสื่อสาร/กลุ่มฐานข้อมูลสารสนเทศ Open Data Portal** (`portal-catalog-cpd-data-go-th`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — ศูนย์เทคโนโลยีสารสนเทศและการสื่อสาร/กลุ่มฐานข้อมูลสารสนเทศ Open Data Portal |
| **吉野ヶ里町オープンデータサイト** (`portal-data-bodik-jp`) | `datasets.search` | Check the license on each dataset before reuse. — 吉野ヶ里町オープンデータサイト |
| **洲本市オープンデータポータル** (`portal-data-city-sumoto-lg-jp`) | `datasets.search`, `datasets.describe`, `records.query` | Check the license on each dataset before reuse. — 洲本市オープンデータポータル |
