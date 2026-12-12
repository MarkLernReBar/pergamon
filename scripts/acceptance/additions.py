"""Check the seven added operations through a running local HTTP deployment."""

from __future__ import annotations

import argparse
import hashlib
import sys
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from pydantic import BaseModel, Field, JsonValue, TypeAdapter

from pergamon.contracts import ExecuteResponse
from pergamon.research import Evidence

sys.path.insert(0, str(Path(__file__).parents[1]))
from live_verify import Case, cases  # noqa: E402

OPERATIONS = {
    ("dbnomics", "observations.get"),
    ("employer-pages", "jobs.list"),
    ("employer-pages", "hiring.notice"),
    ("us-bank-charters", "institutions.search"),
    ("uk-findthatcharity", "organizations.search"),
    ("opencharities", "organizations.search"),
    ("opencharities", "organizations.get"),
}


class Check(BaseModel, extra="forbid"):
    provider: str
    capability: str
    options: dict[str, JsonValue]
    passed: bool = False
    records: int = 0
    hosts: list[str] = Field(default_factory=list)
    fetched_at: datetime | None = None
    kind: str | None = None
    body_sha256: str | None = None
    error: str | None = None


def require(ok: bool, message: str) -> None:
    if not ok:
        raise ValueError(message)


def verify(case: Case, result: ExecuteResponse) -> None:
    """Check published identities and meanings in addition to transport and shape."""
    rows = result.primitives
    require(len(rows) > 0, "No evidence")
    require(len({p.id for p in rows}) == len(rows), "Repeated record ID")
    require(all(p.provider == case.provider for p in rows), "Wrong provider")
    first = rows[0]
    if case.provider == "dbnomics":
        if first.kind != "observation" or len(rows) != 1:
            raise ValueError("Expected a monthly observation")
        code = case.options["series_id"]
        require(
            first.metric == code and first.id.endswith(":" + str(case.options["month"])),
            "Wrong series or month",
        )
        require(bool(first.dimensions.get("series_through")), "Missing archive vintage")
        if code == "LNS14000000":
            require(
                first.unit == "percent" and first.value == 3.7, "Check November 2023 unemployment"
            )
        elif code == "CUUR0000SA0":
            require(
                first.unit == "index (1982–84 = 100)" and first.value == 307.051,
                "Check November 2023 CPI-U",
            )
        else:
            raise ValueError("Add an expected observation for this series")
    elif case.provider == "employer-pages":
        if case.capability == "hiring.notice":
            if first.kind != "document" or len(rows) != 1:
                raise ValueError("Expected a separate employment notice")
            require(
                first.document_type == "employment_notice"
                and "not currently hiring" in (first.content or "").lower(),
                "Hiring notice changed",
            )
        else:
            names = {"ds-air-heating": "D's Air", "my-guy-hvac": "My Guy", "mr-duct": "Mr. Duct"}
            name = names[str(case.options["employer"])]
            require(
                all(
                    p.kind == "job_posting"
                    and p.title
                    and p.url
                    and (p.organization or "").startswith(name)
                    for p in rows
                ),
                "Invalid role, employer or link",
            )
    elif case.provider == "us-bank-charters":
        require(
            len(rows) == 1 and first.kind == "organization" and first.title == case.options["name"],
            "Bank name mismatch",
        )
        require(first.identifiers.get("state") == case.options["state"], "Wrong issuing state")
    else:
        require(all(p.kind == "organization" for p in rows), "Expected organization records")
        if case.provider == "uk-findthatcharity":
            require(
                any(
                    "oxfam" in p.title.lower() and p.identifiers.get("charity_number") == "202918"
                    for p in rows
                ),
                "Missing Oxfam registration",
            )
        elif case.capability == "organizations.search":
            require(
                any(
                    p.identifiers.get("orgid") == "sc/SC005792"
                    and "Scottish Wildlife Trust" in p.title
                    for p in rows
                ),
                "Missing Scottish charity",
            )
        else:
            require(
                first.identifiers.get("orgid") == "ni/101848"
                and first.title == "Ulster Wildlife Trust",
                "Northern Ireland identity mismatch",
            )


def check(client: httpx.Client, case: Case) -> Check:
    report = Check(provider=case.provider, capability=case.capability, options=case.options)
    request = {"provider": case.provider, "capability": case.capability, "options": case.options}
    try:
        full = client.post("/v1/scrape", json=request).raise_for_status()
        result = ExecuteResponse.model_validate_json(full.content)
        receipt = result.provenance
        report.records = len(result.primitives)
        report.fetched_at = receipt.fetched_at
        report.kind = result.primitives[0].kind if result.primitives else None
        report.hosts = sorted({urlsplit(u).hostname or "" for u in receipt.source_urls})
        report.body_sha256 = hashlib.sha256(full.content).hexdigest()
        require(
            bool(receipt.license and receipt.attribution and report.hosts), "Missing provenance"
        )
        require(receipt.upstream_status == 200 and not receipt.cache_hit, "Expected fresh response")
        require(
            all(u.startswith("https://") for u in receipt.source_urls), "Expected HTTPS sources"
        )
        verify(case, result)
        compact = client.post(
            "/v1/records", json={"calls": [request], "limit": 3}
        ).raise_for_status()
        source = Evidence.model_validate_json(compact.content).sources[0]
        require(
            source.status == "ok"
            and source.provenance is not None
            and source.provenance.cache_hit
            and source.provenance.fetched_at == receipt.fetched_at,
            "Compact request did not reuse evidence",
        )
        require(
            [(r.id, r.kind, r.title) for r in source.records]
            == [(r.id, r.kind, r.title) for r in result.primitives[:3]],
            "Compact records differ",
        )
        report.passed = True
    except httpx.HTTPStatusError as exc:
        report.error = f"HTTP {exc.response.status_code}"
    except (httpx.HTTPError, ValueError, KeyError, IndexError) as exc:
        report.error = str(exc) if type(exc) is ValueError else type(exc).__name__
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8000)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    selected = [c for c in cases() if (c.provider, c.capability) in OPERATIONS]
    require({(c.provider, c.capability) for c in selected} == OPERATIONS, "Missing live case")
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=100) as client:
        reports = [check(client, c) for c in selected]
    args.output.write_bytes(
        TypeAdapter(list[Check]).dump_json(reports, indent=2, exclude_none=True) + b"\n"
    )
    print(f"{sum(c.passed for c in reports)}/{len(reports)} live examples passed")
    return int(any(not c.passed for c in reports))


if __name__ == "__main__":
    raise SystemExit(main())
