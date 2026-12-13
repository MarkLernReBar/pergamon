"""Check a group of registered operations through a running local HTTP deployment."""

from __future__ import annotations

import argparse
import hashlib
import sys
import time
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


LIBRARY = {
    ("crossref", "journals.works"),
    ("crossref", "works.updates"),
    ("crossref", "works.references"),
    ("itunes", "apps.get"),
    ("itunes", "apps.search"),
    ("itunes", "podcasts.episodes"),
}

PUBLIC = {
    ("version-docs", "python.resolve"),
    ("version-docs", "readthedocs.versions"),
    ("version-docs", "readthedocs.resolve"),
    ("bluesky", "profiles.search"),
    ("bluesky", "profiles.get"),
    ("steam-reviews", "reviews.app"),
}

WORKFLOWS = {
    ("gleif", "lei-records.parents"),
    ("fr-recherche-entreprises", "companies.market"),
    ("adviews","commercials.get"),
    ("adviews","commercials.search"),
    ("fleet-sales","equipment-sales.search"),
    ("google-trends-rss","searches.trending"),
    ("contracts-finder","notices.buyer_contacts"),
}

FILINGS = {("sec", "financials.concept"), ("sec", "filings.history"), ("sec", "companies.search")}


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
    elapsed_ms: int | None = None
    cached_ms: int | None = None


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
    if (case.provider,case.capability) in WORKFLOWS:
        if case.provider=="adviews":
            for ad in rows:
                require(bool(ad.attributes.get("advertiser") and ad.attributes.get("era_label")),
                        "Missing advertiser or commercial era")
                if case.capability=="commercials.get":
                    require(ad.identifiers.get("internet_archive")==case.options["identifier"],
                            "Different commercial")
                else:
                    require(str(case.options["query"]).casefold() in ad.title.casefold(),
                            "Wrong advertiser or product")
        elif case.provider=="fleet-sales":
            for sale in rows:
                require(sale.kind=="observation" and sale.metric=="completed_sale_price"
                        and sale.unit=="USD" and sale.observed_at is not None
                        and all(sale.dimensions[k]==case.options[k] for k in ("make","model")),
                        "Missing or unrelated sale")
        elif case.provider=="google-trends-rss":
            for term in rows:
                require(term.kind=="observation" and term.value>0
                        and term.dimensions["geo"]==case.options["geo"]
                        and term.dimensions["comparison"]=="at_least",
                        "Wrong country or missing lower bound")
        elif case.provider=="fr-recherche-entreprises":
            require(all(r.attributes.get("department")==case.options["department"]
                        and r.attributes.get("status")=="active"
                        and r.attributes.get("naf")==case.options["activity"]
                        and r.identifiers["siret_local"].startswith(r.identifiers["siren"])
                        for r in rows), "Unverified activity or local establishment")
        elif case.provider=="contracts-finder":
            require(all(r.identifiers.get("notice_id")==case.options["notice_id"]
                        and bool(r.attributes.get("contact_email"))
                        and r.attributes.get("contact_email_domain")=="espo.org"
                        for r in rows), "Missing buyer mailbox or different notice")
        elif case.provider=="gleif":
            require(first.identifiers["lei"]==case.options["lei"],"Wrong child")
            for role in ("direct","ultimate"):
                require(any(r.attributes.get("role")==role
                            and r.attributes["child_lei"]==case.options["lei"]
                            and r.attributes["parent_lei"]=="INR2EJN1ERAN0W5ZP974"
                            for r in rows), "Unconfirmed parent relationship")
            require(any(r.identifiers.get("lei")=="INR2EJN1ERAN0W5ZP974"
                        and r.title=="MICROSOFT CORPORATION" for r in rows), "Wrong parent")
    elif case.provider == "version-docs":
        if case.capability == "python.resolve":
            release = first.identifiers.get("python_release", "")
            require(release.startswith(str(case.options["version"]) + "."), "Wrong release")
            require(first.attributes.get("module") == case.options["module"], "Wrong module")
        else:
            require(all(r.identifiers["readthedocs_project"] == case.options["project"]
                        for r in rows), "Wrong documentation project")
            if case.capability == "readthedocs.resolve":
                require(first.identifiers["version"].lstrip("v") == case.options["version"],
                        "Wrong documentation version")
    elif case.provider == "bluesky":
        require(all(isinstance(r.attributes.get("followers_count"), int) for r in rows),
                "Missing follower count")
        if case.capability == "profiles.get":
            require(first.identifiers["bluesky_did"] == case.options["actor"], "Wrong DID")
        else:
            for r in rows:
                hit = r.attributes.get("topic_evidence")
                require(isinstance(hit, dict) and bool(hit.get("matched_terms")), "No topic match")
    elif case.provider == "steam-reviews":
        require(all(r.identifiers.get("steam_app_id") == str(case.options["app_id"]) for r in rows),
                "Wrong Steam app")
        require(first.kind == "observation" and first.value > 0 and len(rows) > 1, "No reviews")
    elif case.provider == "crossref":
        if case.capability == "works.updates":
            notices = {(row.identifiers.get("doi"), row.attributes.get("type")) for row in rows}
            require(
                ("10.1016/s0140-6736(10)60175-4", "retraction") in notices
                and ("10.1016/s0140-6736(04)15715-2", "correction") in notices,
                "Missing correction or retraction",
            )
            require(
                all(row.attributes.get("subject_doi") == case.options["doi"] for row in rows),
                "Update about a different paper",
            )
        elif case.capability == "works.references":
            require(
                all(row.attributes.get("cited_by_doi") == case.options["doi"] for row in rows),
                "Wrong citing paper",
            )
            require(bool(result.page and result.page.next_cursor), "Expected another page")
        else:
            for row in rows:
                issns = row.attributes.get("ISSN")
                require(isinstance(issns, list) and case.options["issn"] in issns, "Wrong journal")
    elif case.provider == "itunes":
        require(
            all(
                row.identifiers.get("store_country") == str(case.options["country"]).upper()
                for row in rows
            ),
            "Wrong storefront",
        )
        if case.capability == "podcasts.episodes":
            require(
                all(
                    row.attributes.get("podcast_id") == case.options["podcast_id"]
                    and row.attributes.get("guid")
                    for row in rows
                ),
                "Wrong show or missing GUID",
            )
        else:
            require(
                any(
                    row.identifiers.get("itunes_id") == "570060128"
                    and row.attributes.get("bundle_id") == "com.duolingo.DuolingoMobile"
                    and row.attributes.get("publisher")
                    for row in rows
                ),
                "Missing exact app",
            )
    elif case.provider == "sec":
        if case.capability == "companies.search":
            require(
                any(
                    row.identifiers.get("cik") == "0000320193"
                    and row.identifiers.get("ticker") == "AAPL"
                    for row in rows
                ),
                "Wrong issuer",
            )
        else:
            for row in rows:
                require(row.identifiers.get("cik") == "0000320193", "Wrong issuer")
                if case.capability == "financials.concept":
                    require(
                        row.kind == "observation"
                        and row.unit == case.options["unit"]
                        and str(case.options["concept"]) in row.metric,
                        "Wrong fact",
                    )
                else:
                    require(row.kind == "filing" and bool(row.accession_number), "Missing filing")
    elif case.provider == "dbnomics":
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
        started = time.monotonic()
        full = client.post("/v1/scrape", json=request).raise_for_status()
        report.elapsed_ms = round((time.monotonic() - started) * 1000)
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
        started = time.monotonic()
        compact = client.post(
            "/v1/records", json={"calls": [request], "limit": 3}
        ).raise_for_status()
        report.cached_ms = round((time.monotonic() - started) * 1000)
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
    groups = {"0.4": OPERATIONS, "library": LIBRARY, "sec": FILINGS, "public": PUBLIC,
              "workflows": WORKFLOWS}
    parser.add_argument("--group", choices=groups, default="0.4")
    args = parser.parse_args()
    operations = groups[args.group]
    selected = [c for c in cases() if (c.provider, c.capability) in operations]
    require({(c.provider, c.capability) for c in selected} == operations, "Missing live case")
    with httpx.Client(base_url=f"http://127.0.0.1:{args.port}", timeout=100) as client:
        reports = [check(client, c) for c in selected]
    args.output.write_bytes(
        TypeAdapter(list[Check]).dump_json(reports, indent=2, exclude_none=True) + b"\n"
    )
    print(f"{sum(c.passed for c in reports)}/{len(reports)} live examples passed")
    return int(any(not c.passed for c in reports))


if __name__ == "__main__":
    raise SystemExit(main())
