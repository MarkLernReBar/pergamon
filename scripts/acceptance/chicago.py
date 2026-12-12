"""Reconcile a saved answer against the City's full business license register."""

from __future__ import annotations

import argparse
import hashlib
import json
from collections import defaultdict
from datetime import date
from pathlib import Path

import httpx
from checks import Answer, grounded, resolve, same_value
from pydantic import BaseModel, JsonValue

QUESTION = (
    "Find active commercial HVAC contractors in Chicago, identify the legal operators, "
    "determine which have received government contracts, check which are hiring, "
    "and deliver a deduplicated dataset with supporting evidence."
)


class License(BaseModel):
    account_number: str
    license_id: str
    legal_name: str
    business_activity_id: str


def reference(day: date) -> tuple[list[License], str]:
    # Independent full-history view and numeric activity code. Avoid a name search.
    limit = 5000
    params: dict[str, str | int] = {
        "$select": "account_number,license_id,legal_name,business_activity_id",
        "$where": "city='CHICAGO' AND state='IL' AND license_status='AAI' "
        "AND business_activity_id like '%902%' "
        f"AND license_start_date <= '{day.isoformat()}T00:00:00.000' "
        f"AND expiration_date >= '{day.isoformat()}T00:00:00.000'",
        "$limit": limit,
        "$order": "license_id",
    }
    result = httpx.get(
        "https://data.cityofchicago.org/resource/r5kz-chrr.json",
        params=params,
        headers={"User-Agent": "Pergamon/verification"},
        timeout=60,
    ).raise_for_status()
    rows = [License.model_validate(v) for v in result.json()]
    if not rows or len(rows) >= limit:
        raise ValueError("Empty or truncated reference set")
    return [
        row for row in rows if "902" in {v.strip() for v in row.business_activity_id.split("|")}
    ], str(result.url)


def check(payload: dict[str, JsonValue], expected: list[License]) -> dict[str, JsonValue]:
    answer = Answer.model_validate(payload)
    actual: dict[str, str] = {}
    names: dict[str, set[str]] = defaultdict(set)
    for item in expected:
        names[item.account_number].add(item.legal_name)
    linked = {"government_contract": 0, "hiring": 0}
    for i, row in enumerate(answer.rows):
        account = str(row.fields["account_number"].value)
        if account in actual or row.fields["legal_name"].value not in names.get(account, set()):
            raise ValueError(f"Unexpected, duplicate or mislabeled operator in row {i}")
        actual[account] = row.fields["legal_name"].record_id
        for name, cell in row.fields.items():
            src = answer.sources[cell.source]
            (record,) = [r for r in src.records if r.id == cell.record_id]
            if (
                not grounded(src)
                or cell.value is None
                or not same_value(cell.value, resolve(record.model_dump(mode="json"), cell.path))
            ):
                raise ValueError(f"Untraceable field {i}/{name}")
        for key in linked:
            if key in row.fields and row.fields[key].confidence != "candidate":
                cell = row.fields[key]
                source = answer.sources[cell.source]
                if source.call.provider == "socrata":
                    if (
                        key != "government_contract"
                        or source.call.options.get("dataset_id") != "rsxa-ify5"
                    ):
                        raise ValueError("Wrong dataset for claim")
                elif not any(
                    r.id == cell.record_id
                    and r.kind == ("award" if key == "government_contract" else "job_posting")
                    for r in source.records
                ):
                    raise ValueError("Wrong source record type for claim")
                linked[key] += 1
            elif not row.gaps.get(key):
                raise ValueError(f"Missing explanation for {i}/{key}")
    if not names or actual.keys() != names.keys():
        raise ValueError(f"{len(actual)} operators returned, {len(names)} expected")
    return {
        "operators": len(actual),
        "licenses": len(expected),
        "asserted": dict[str, JsonValue](linked),
        "unresolved": {k: len(actual) - v for k, v in linked.items()},
        "account_set_sha256": hashlib.sha256("\n".join(sorted(actual)).encode()).hexdigest(),
        "status": answer.status,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("answer", type=Path)
    parser.add_argument("--date", type=date.fromisoformat, required=True)
    parser.add_argument("--output", type=Path, required=True)
    opts = parser.parse_args()
    records, url = reference(opts.date)
    result = check(json.loads(opts.answer.read_text()), records)
    result["reference"] = url
    opts.output.write_text(json.dumps(result, indent=2) + "\n")
    print(result)
