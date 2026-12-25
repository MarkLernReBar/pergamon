"""Check the go-to-market source inventory and write its reading copy.

Run offline, with no downloads:

    uv run python research/scripts/check_gtm_sources.py           # check only
    uv run python research/scripts/check_gtm_sources.py --write   # also write the page

`research/data/gtm_sources.json` lists sources Pergamon does not have yet. Every operation says
which existing record kind it returns and which upstream field fills each of our fields. This
script proves that the mapping fits the real models. It does not prove that an upstream field
exists. Only operations with a `sample` have been compared with a real record.

In a mapping, `=text` is a fixed value and anything else is the upstream field name.
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path
from typing import Any, get_args, get_origin

from pydantic import ValidationError

from pergamon.primitives import PRIMITIVE_TYPES, PrimitiveBase
from pergamon.sales_facts import fact_map
from pergamon.taxonomy import categories

ROOT = Path(__file__).resolve().parents[2]
SOURCE = ROOT / "research/data/gtm_sources.json"
PAGE = ROOT / "research/gtm-sources.md"
REGISTRY = ROOT / "docs/assets/providers.json"

KINDS: dict[str, type[PrimitiveBase]] = {
    model.model_fields["kind"].default: model for model in PRIMITIVE_TYPES
}
RESERVED = {"id", "kind", "provider", "identifiers", "labels", "attributes"}
ACCESS = {
    "keyless": "No key",
    "free_key": "Free key",
    "bulk_file": "File import",
}
EVIDENCE = {
    "live": "Records read",
    "documented": "Documented",
    "unverified": "Not checked",
}
PEOPLE = {"none", "role", "business", "named"}
SNAKE = re.compile(r"[a-z][a-z0-9_]*")
PLACEHOLDERS = ("2026-01-01", "1", "https://example.org/")


def load() -> dict[str, Any]:
    data: dict[str, Any] = json.loads(SOURCE.read_text(encoding="utf-8"))
    return data


def registry() -> dict[str, set[str]]:
    listing = json.loads(REGISTRY.read_text(encoding="utf-8"))
    rows = listing["providers"] if isinstance(listing, dict) else listing
    return {
        row["id"]: {op["id"] if isinstance(op, dict) else op for op in row["operations"]}
        for row in rows
    }


def _is_list(model: type[PrimitiveBase], field: str) -> bool:
    annotation = model.model_fields[field].annotation
    return get_origin(annotation) is list or any(
        get_origin(arg) is list for arg in get_args(annotation)
    )


def _build(operation: dict[str, Any], sample: dict[str, Any] | None) -> list[str]:
    """Build the record. With a sample, use its values. Without one, use placeholders."""
    model = KINDS[operation["kind"]]
    problems: list[str] = []

    def read(path: str) -> Any:
        if path.startswith("="):
            return path[1:]
        assert sample is not None
        if path not in sample:
            problems.append(f"sample has no field {path!r}")
            return None
        return sample[path]

    # Every adapter writes its own title, so it never comes from the mapping.
    base: dict[str, Any] = {"id": "sample:1", "provider": "sample", "title": "Sample"}
    if sample is not None:
        for field, path in operation["fields"].items():
            value = read(path)
            if value in (None, ""):
                continue
            base[field] = [value] if _is_list(model, field) and value is not None else value
        base["identifiers"] = {
            key: str(value)
            for key, path in operation.get("identifiers", {}).items()
            if (value := read(path)) not in (None, "")
        }
        try:
            model.model_validate(base)
        except ValidationError as error:
            problems.append(f"sample does not build a {operation['kind']}: {error}")
        return problems

    for field, path in operation["fields"].items():
        options: tuple[Any, ...] = (path[1:],) if path.startswith("=") else PLACEHOLDERS
        for option in options:
            value = [option] if _is_list(model, field) else option
            try:
                model.__pydantic_validator__.validate_assignment(
                    model.model_construct(**base), field, value
                )
                break
            except ValidationError:
                continue
        else:
            problems.append(f"{field} on {operation['kind']} cannot take a plain value")
    return problems


def _check_operation(operation: dict[str, Any]) -> list[str]:
    kind = operation["kind"]
    if kind not in KINDS:
        return [f"unknown record kind {kind!r}"]
    model = KINDS[kind]
    allowed = set(model.model_fields) - RESERVED
    fields = set(operation["fields"])
    problems = [f"{kind} has no field {name!r}" for name in sorted(fields - allowed)]
    # The title is always written by the adapter, so it is not part of a mapping.
    required = {
        name
        for name, info in model.model_fields.items()
        if info.is_required() and name not in RESERVED | {"title"}
    }
    problems += [f"{kind} needs {name!r}" for name in sorted(required - fields)]
    for group in ("identifiers", "attributes"):
        problems += [
            f"{group} key {key!r} is not snake_case"
            for key in operation.get(group, {})
            if not SNAKE.fullmatch(key)
        ]
    return problems or _build(operation, operation.get("sample"))


def check(data: dict[str, Any]) -> list[str]:
    known = registry()
    facts = {fact.id for fact in fact_map().facts}
    gaps = {gap.id for gap in fact_map().not_covered}
    names = {category.name for category in categories()}
    problems: list[str] = []
    seen: set[str] = set()

    for source in data["sources"]:
        where = source["id"]
        found: list[str] = []
        if where in seen:
            found.append("listed twice")
        seen.add(where)
        if where in known:
            found.append("this provider already exists")
        mode, _, target = source["integration"].partition(":")
        if mode == "extend":
            if target not in known:
                found.append(f"cannot extend missing provider {target!r}")
        elif mode == "route":
            provider, _, operation = target.partition(":")
            if operation not in known.get(provider, set()):
                found.append(f"route {target!r} is not installed")
        elif mode == "portal" or mode == "new":
            if target:
                found.append(f"{mode!r} takes no target")
        else:
            found.append(f"unknown integration {mode!r}")
        if source["tier"] not in {1, 2, 3} or source["effort"] not in {1, 2, 3}:
            found.append("tier and effort run from 1 to 3")
        if set(source["value"]) != {"company", "contact", "market"} or not all(
            score in {0, 1, 2, 3} for score in source["value"].values()
        ):
            found.append("value needs company, contact and market scores from 0 to 3")
        if source["category"] not in names:
            found.append(f"unknown category {source['category']!r}")
        for key, options in (("access", ACCESS), ("evidence", EVIDENCE), ("people", PEOPLE)):
            if source[key] not in options:
                found.append(f"unknown {key} {source[key]!r}")
        found += [f"unknown fact {item!r}" for item in source["facts"] if item not in facts]
        found += [f"unknown gap {item!r}" for item in source["closes"] if item not in gaps]
        if not source["operations"]:
            found.append("no operation")
        if source["evidence"] == "live" and not any(
            "sample" in operation for operation in source["operations"]
        ):
            found.append("a live source needs a sample record")
        if not source["evidence_url"].startswith("https://"):
            found.append("evidence_url must be https")
        for operation in source["operations"]:
            found += [f"{operation['capability']}: {item}" for item in _check_operation(operation)]
        problems += [f"{where}: {item}" for item in found]
    return problems


def _fit(source: dict[str, Any]) -> str:
    kinds = sorted({operation["kind"] for operation in source["operations"]})
    mode, _, target = source["integration"].partition(":")
    how = {
        "new": "New provider",
        "extend": f"Extends `{target}`",
        "route": f"Installed: `{target.rpartition(':')[0]}`",
        "portal": "New portal",
    }[mode]
    return f"{how}. {', '.join(f'`{kind}`' for kind in kinds)}"


def _score(source: dict[str, Any]) -> str:
    value = source["value"]
    return f"{value['company']} / {value['contact']} / {value['market']}"


TIERS = {
    1: ("Build first", "High value for most sales teams."),
    2: ("Build next", "Strong for one region, one industry or one kind of question."),
    3: ("Later", "Narrow, harder to build or not checked well enough yet."),
}


def render(data: dict[str, Any]) -> str:
    sources = data["sources"]
    counts = {key: sum(row["evidence"] == key for row in sources) for key in EVIDENCE}
    gaps = {gap.id: gap.label for gap in fact_map().not_covered}
    lines = [
        "# Sources to add for sales, revenue operations and market research",
        "",
        "<!-- Generated by research/scripts/check_gtm_sources.py. Edit the JSON instead. -->",
        "",
        (
            f"{len(sources)} sources Pergamon does not have or does not point to yet, checked on "
            f"{data['checked_on']}. Each one maps to record kinds in `src/pergamon/primitives.py`. "
            "No new kind is needed."
        ),
        "",
        "## How to read this",
        "",
        "- **Value** is company / contact / market, each from 0 to 3. The scores are judgments.",
        "- **Work** runs from 1 (small) to 3 (large).",
        f"- **Records read** ({counts['live']}): a real record was opened and built into our model.",
        (
            f"- **Documented** ({counts['documented']}): a search result or column list "
            "described it. No record was read, so upstream field names are proposals."
        ),
        (
            f"- **Not checked** ({counts['unverified']}): from general knowledge. Confirm the source, "
            "its fields and its license before any work."
        ),
        "",
        (
            "Field mappings, joins and licenses are in "
            "[`data/gtm_sources.json`](data/gtm_sources.json)."
        ),
        "",
        "## Gaps these would close",
        "",
        "These facts are listed as not covered in `src/pergamon/data/sales_facts.json`.",
        "",
        "| Gap | Sources |",
        "| --- | --- |",
    ]
    for gap, label in gaps.items():
        names = [row["name"] for row in sources if gap in row["closes"]]
        lines.append(f"| {label} | {'; '.join(names) or 'No free source found'} |")
    for tier, (title, note) in TIERS.items():
        rows = [row for row in sources if row["tier"] == tier]
        lines += [
            "",
            f"## {title} ({len(rows)})",
            "",
            note,
            "",
            "| Source | Value | Work | What it adds | Limits | Access | Fit | Status |",
            "| --- | --- | --- | --- | --- | --- | --- | --- |",
        ]
        rows.sort(key=lambda row: (-sum(row["value"].values()), row["effort"], row["name"]))
        lines += [
            f"| [{row['name']}]({row['evidence_url']}) | {_score(row)} | {row['effort']} | "
            f"{row['why']} | {row['limits']} | {ACCESS[row['access']]} | {_fit(row)} | "
            f"{EVIDENCE[row['evidence']]} |"
            for row in rows
        ]
    lines += ["", "## Left out", "", "| Source | Why |", "| --- | --- |"]
    for row in data["excluded"]:
        name = f"[{row['name']}]({row['url']})" if "url" in row else row["name"]
        lines.append(f"| {name} | {row['reason']} |")
    named = sum(row["people"] == "named" for row in sources)
    lines += [
        "",
        "## Rules for contact data",
        "",
        (
            f"{named} sources can name a person. Return a person's name, role and employer, plus a "
            "business phone or email only when the publisher posts it for that role. Drop birth dates, "
            "home addresses and personal phones. Check local marketing law before outreach, above all "
            "in the UK and EU."
        ),
        "",
    ]
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    parser.add_argument("--write", action="store_true", help="write research/gtm-sources.md")
    arguments = parser.parse_args()
    data = load()
    problems = check(data)
    if problems:
        print("\n".join(problems))
        return 1
    if arguments.write:
        PAGE.write_text(render(data), encoding="utf-8")
    print(f"{len(data['sources'])} sources fit the schema")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
