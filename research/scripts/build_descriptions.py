"""Write Pergamon's own integration/access summaries into the research plan.

Run offline, with no downloads:

    python research/scripts/build_descriptions.py
    python scripts/build_catalog_data.py

`research/data/provider_endpoint_plan.json` keeps only facts Pergamon needs in
order to plan and review an integration: slug, name, directory category, access
classification, source family, upstream host, endpoint recipe, self-host
strategy, plan confidence, licence class/note, shape and the directory listing
URL used as provenance. Every `description` value is generated here from those
fields. The Alexandria directory's editorial prose, icon URLs and any other
copied text are not carried over, and no provider content is reproduced.

The vocabulary below maps our own classifications onto plain language. It is
deliberately explicit about what is *not* claimed: a pattern-inferred entry has
no proven endpoint, and public access is not an open-data licence.
"""

from __future__ import annotations

import json
from collections import Counter
from pathlib import Path

PLAN = Path("research/data/provider_endpoint_plan.json")

ACCESS = {
    "include_free_or_public": "public or keyless access",
    "include_free_registration": "free registration or credential access",
    "skip_paid": "paid or proprietary access, which Pergamon excludes",
    "skip_non_data": "a notice rather than a data source, which Pergamon excludes",
}

ROUTE = {
    "arcgis_rest": "an ArcGIS REST layer query route",
    "bulk_download": "a scheduled bulk file download route",
    "ckan": "a CKAN package and datastore route",
    "composite": "a composite index built over several underlying adapters",
    "direct_api": "a source-specific direct API route",
    "drupal_jsonapi": "a Drupal JSON:API route",
    "graphql": "allow-listed anonymous GraphQL operations",
    "gtfs": "a GTFS feed load into a spatial store",
    "job_board_api": "a public job-board API route",
    "json_xhr": "the anonymous JSON route behind the public page",
    "mediawiki_api": "a MediaWiki action API route",
    "non_data": "no data route at all",
    "oai_pmh": "an OAI-PMH harvesting route",
    "paid": "no Pergamon route",
    "public_api": "a typed wrapper around the documented public API",
    "rss_atom": "a feed polling route",
    "sdmx": "an SDMX dataflow route",
    "sitemap_html": "a sitemap-driven HTML extraction route",
    "socrata": "a Socrata catalog and SoQL query route",
    "source_discovery": "a source-discovery spike before any endpoint is claimed",
    "wordpress_rest": "a WordPress REST route",
}

CONFIDENCE = {
    "source-specific": (
        "The recipe is source-specific: the route was traced from the "
        "provider's own public interface."
    ),
    "pattern-inferred": (
        "The recipe is pattern-inferred: a discovery spike has to confirm the "
        "endpoint before an adapter exists."
    ),
    "composite": (
        "The recipe is a composite plan: coverage and refresh policy belong to "
        "Pergamon rather than to a single upstream."
    ),
    "excluded": "No endpoint recipe is claimed for this entry.",
}

LICENCE = {
    "explicit_license_stated": (
        "An explicit upstream licence is stated; attribution and record-level "
        "rights still apply."
    ),
    "public_sector_terms": (
        "This is a public-sector source; reuse terms still need checking."
    ),
    "public_access_terms_unverified": (
        "Public access is not an open-data licence; terms and per-record rights "
        "still need review."
    ),
    "paid_proprietary": "",
    "not_applicable": "",
}

KEEP = [
    "name",
    "slug",
    "url",
    "guide_url",
    "description",
    "directory_category",
    "provider_domain",
    "tool_count",
    "access",
    "source_family",
    "upstream",
    "free_endpoint_recipe",
    "self_host_strategy",
    "plan_confidence",
    "license_class",
    "license_and_access_note",
]


def describe(row: dict[str, object]) -> str:
    name = str(row["name"])
    category = str(row["directory_category"])
    host = str(row.get("provider_domain") or row.get("upstream") or "an unlisted upstream")
    access = ACCESS[str(row["access"])]
    family = str(row["source_family"])
    confidence = str(row["plan_confidence"])
    licence_class = str(row["license_class"])
    tools = row.get("tool_count")
    shape = f"Directory shape: {tools} advertised tools." if tools else ""
    provenance = f"Listing provenance: {row['url']}."
    recipe = str(row["free_endpoint_recipe"])

    if str(row["access"]) in {"skip_paid", "skip_non_data"}:
        reason = recipe.removeprefix("Skipped: ").strip()
        return (
            f"{name} ({category}) is catalogued with {access}. "
            f"Exclusion reason: {reason} {shape} "
            f"No endpoint recipe is claimed and no records are ingested. {provenance} "
            f"Pergamon distributes no provider content."
        ).replace("  ", " ")

    return (
        f"{name} ({category}) is catalogued with {access} at {host}. "
        f"Pergamon plans {ROUTE[family]}. {CONFIDENCE[confidence]} "
        f"{LICENCE[licence_class]} {shape} Pergamon runs the integration in your "
        f"deployment and distributes no provider content. {provenance}"
    ).replace("  ", " ")


def main() -> None:
    rows = json.loads(PLAN.read_text(encoding="utf-8"))
    if len(rows) != 1100:
        raise SystemExit(f"Expected 1100 plan rows, found {len(rows)}")

    droppable = {"icon_url"}
    unexpected = {key for row in rows for key in row} - set(KEEP) - droppable
    if unexpected:
        raise SystemExit(f"Unplanned fields in the plan: {sorted(unexpected)}")
    rows = [{key: value for key, value in row.items() if key not in droppable} for row in rows]

    for row in rows:
        row["description"] = describe(row)

    descriptions = [row["description"] for row in rows]
    slugs = [row["slug"] for row in rows]
    if len(set(slugs)) != len(rows):
        raise SystemExit("Duplicate slugs in the plan")
    if len(set(descriptions)) != len(rows):
        duplicates = sorted({d for d in descriptions if descriptions.count(d) > 1})
        raise SystemExit(f"Descriptions are not unique: {len(duplicates)} repeats")
    for row, description in zip(rows, descriptions, strict=True):
        if not description.strip():
            raise SystemExit(f"Empty description for {row['slug']}")
        if str(row["url"]) not in description:
            raise SystemExit(f"Description for {row['slug']} is missing its provenance link")

    ordered = [{key: row[key] for key in KEEP if key in row} for row in rows]
    PLAN.write_text(
        json.dumps(ordered, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    counts = Counter(str(row["access"]) for row in rows)
    print(f"Wrote {len(ordered)} descriptions")
    print(f"Access: {dict(counts)}")
    print(f"Unique descriptions: {len(set(descriptions))}")


if __name__ == "__main__":
    main()
