# Keep series and institution identities distinct on refresh

The FDIC institution mapper read the holding company's RSSD number from
RSSDHCR as the bank's own number. The World Bank series mapper expected
an object in a field the adapter returns as a string. Different indicators
could therefore share the same record ID for a country and year.

Use FED_RSSD for the bank. Keep RSSDHCR separately in
`holding_company_rssd_id` and the primitive identifier
`fdic_holding_company_rssd_id`. An absent bank identifier stays absent.
Keep the certificate as the stable institution key. Use the actual
indicator code in World Bank identifiers and keys. Pass a single requested
year through to the publisher's date filter.

Existing raw field names remain available. Cached entries for these two
providers expire under a new namespace. Refreshes from older snapshots
can show a new World Bank row and an unobserved legacy key. Rebuild local
joins on the correct identifiers. Retaining generic series IDs or falling
back to a parent's ID would make distinct records indistinguishable.
