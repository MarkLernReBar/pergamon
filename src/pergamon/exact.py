"""Validate the requested identifier and flag missing fields on public record lookups."""

from __future__ import annotations

import re

from pergamon.questions import Row
from pergamon.research import RecordCall
from pergamon.run import Pick, Run

_REQUESTED: dict[str, dict[str, str]] = {
    "openfoodfacts": {
        r"ingredients?": "ingredients_text",
        r"brands?": "brand",
        r"labels?": "labels_tags",
        r"calories?|nutrition": "nutriments",
        r"allergens?": "allergens_tags",
    },
    "openbeautyfacts": {r"brands?": "brand", r"ingredients?": "ingredients_text"},
    "npmjs": {
        r"maintain(?:s|ers?|ed)?": "maintainer_handles",
        r"versions?": "version",
        r"licen[cs]e": "license",
    },
    "pypi": {r"versions?": "version", r"licen[cs]e": "license_expression"},
    "crates": {r"versions?": "max_version", r"downloads?": "downloads"},
    "github": {
        r"stars?": "stargazers_count",
        r"forks?": "forks_count",
        r"licen[cs]e": "license_spdx",
        r"language": "language",
        r"default branch": "default_branch",
        r"open issues": "open_issues_count",
        r"archived": "archived",
    },
    "aviationweather": {r"temperature": "temperature_c", r"wind speed": "wind_speed_kt"},
}


def _station(pick: Pick) -> str:
    dims = pick.record.facts.get("dimensions")
    return str(dims.get("station") or "") if isinstance(dims, dict) else ""


def _bound(pick: Pick, request: RecordCall) -> bool:
    options = request.options
    if request.provider == "github":
        return pick.record.title.casefold() == f"{options['owner']}/{options['repo']}".casefold()
    if request.provider in {"openfoodfacts", "openbeautyfacts"}:
        return pick.record.identifiers.get("barcode") == options["barcode"]
    if request.provider == "aviationweather":
        return _station(pick) in str(options["stations"]).split(",")
    if request.provider == "pypi":

        def project(value: str) -> str:
            return re.sub(r"[-_.]+", "-", value.casefold())

        return project(pick.record.title) == project(str(options["project"]))
    if request.provider == "npmjs":
        return pick.record.title == options["package"]
    if request.provider == "crates":
        return pick.record.title.casefold() == str(options["crate"]).casefold()
    return False


def _row(run: Run, pick: Pick, provider: str) -> Row:
    row = pick.row()
    question = run.request.question
    for pattern, field in _REQUESTED[provider].items():
        if not re.search(rf"\b(?:{pattern})\b", question, re.I):
            continue
        if field not in row.fields or row.fields[field].value in ("", [], {}, "NOASSERTION"):
            row.gaps[field] = "The requested field was not established by this record."
        elif field in pick.record.shortened:
            row.gaps[field] = "Only part of this field is visible. Consult the cited source."
    if provider == "openfoodfacts":
        if re.search(r"\b(?:allergens?|allergies|safe|nutrition|calories?)\b", question, re.I):
            run.note(
                "Product data comes from contributors. Check the product label for the "
                "basis of the amounts and any allergy information."
            )
        if re.search(r"\bcalories?\b", question, re.I):
            nutrition = pick.record.facts.get("nutriments")
            if not isinstance(nutrition, dict) or all(
                nutrition.get(f"energy-kcal_{key}") is None for key in ("100g", "serving")
            ):
                row.gaps["calories"] = "No calorie amount for 100 g or a serving was published."
        tags = pick.record.facts.get("ingredients_analysis_tags")
        for name in ("vegetarian", "vegan"):
            if not re.search(rf"\b{name}\b", question, re.I):
                continue
            run.note("Ingredient flags are the contributor database's classification.")
            answers = {f"en:{name}", f"en:non-{name}"}
            if (
                not isinstance(tags, list)
                or sum(tag in tags for tag in answers) != 1
                or (f"en:{name}-status-unknown" in tags)
            ):
                row.gaps[name] = f"The publisher did not give a definite {name} classification."
    if provider == "github" and "open_issues_count" in row.fields:
        run.note("The publisher's open issue count includes open pull requests.")
    if provider == "aviationweather" and "observed_at" not in row.fields:
        row.gaps["observed_at"] = "The weather observation had no verified timestamp."
    return row


def readback(run: Run, records: list[Pick]) -> list[Row] | None:
    if len(run.report.calls) != 1:
        return None
    request = run.report.calls[0]
    if request.provider not in _REQUESTED or request.capability not in {
        "products.get",
        "packages.get",
        "crates.get",
        "metar.current",
        "repos.get",
    }:
        return None
    matches = [p for p in records if _bound(p, request)]
    if len(matches) != len(records):
        run.note(
            "A returned identifier differs from the request. That record was excluded.",
            incomplete=True,
        )
    if request.provider == "aviationweather":
        requested = set(str(request.options["stations"]).split(","))
        missing = sorted(requested - {_station(p) for p in matches})
        if missing:
            run.note("No observation returned for " + ", ".join(missing) + ".", incomplete=True)
    return [_row(run, p, request.provider) for p in matches]
