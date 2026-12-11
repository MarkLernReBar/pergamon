"""Package the research plan as the catalog the runtime serves.

    python research/scripts/build_descriptions.py   # own integration/access text
    python scripts/build_catalog_data.py            # package catalog JSON

Both steps are offline and deterministic: they read the committed plan file and
never download provider content. The catalog keeps only what the runtime needs
to classify an entry and to plan integration: slug, name, category, access
class, source family, upstream host, endpoint recipe, licence class/note,
directory listing URL, guide URL and Pergamon's own description.
"""

from __future__ import annotations

import json
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
source = ROOT / "research/data/provider_endpoint_plan.json"
target_dir = ROOT / "src/pergamon/data"

EXPECTED = 1100
keep = [
    "slug",
    "name",
    "directory_category",
    "access",
    "source_family",
    "upstream",
    "provider_domain",
    "free_endpoint_recipe",
    "license_class",
    "license_and_access_note",
    "url",
    "guide_url",
    "description",
]

rows = json.loads(source.read_text(encoding="utf-8"))
if len(rows) != EXPECTED:
    raise SystemExit(f"Expected {EXPECTED} plan rows, found {len(rows)}")
slugs = [str(row["slug"]) for row in rows]
if len(set(slugs)) != len(slugs):
    raise SystemExit("Duplicate slugs in the plan")

compact = [{key: row.get(key) for key in keep} for row in rows]
descriptions = [str(entry["description"] or "") for entry in compact]
if len(set(descriptions)) != len(compact):
    raise SystemExit("Catalog descriptions are not unique")
for entry, description in zip(compact, descriptions, strict=True):
    if not description:
        raise SystemExit(f"Missing description for {entry['slug']}")
    if str(entry["url"]) not in description:
        raise SystemExit(f"Description for {entry['slug']} is missing its provenance link")

target_dir.mkdir(parents=True, exist_ok=True)
(target_dir / "provider_catalog.json").write_text(
    json.dumps(compact, ensure_ascii=False, separators=(",", ":")) + "\n",
    encoding="utf-8",
)
(target_dir / "__init__.py").write_text('"""Packaged provider catalog data."""\n')
print(f"Wrote {len(compact)} catalog entries")
