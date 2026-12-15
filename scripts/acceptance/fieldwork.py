"""Rebuild the public Texas fieldwork fixture from the audited evidence packet.

The evidence packet (Texas-evidence.json) holds the saved observations: 30 Texas
FY 2027 certified Form 470 internet requests from 8-14 December 2026, their RFP
attachments, the matched FY 2026 funding requests with pre-discount costs, and
the one applicant whose submission deadline was read in the original documents
(Klein ISD). This script folds that packet into the interactive example file
(docs/assets/fieldwork.json) while carrying the kind labels and the Docplanner
employer story over from the file it replaces.

Usage:
    python scripts/acceptance/fieldwork.py --evidence Texas-evidence.json \
        --prior docs/assets/fieldwork.json --out docs/assets/fieldwork.json

`--prior` may be the file being replaced (the run is idempotent) or its HEAD
version, e.g. `git show HEAD:docs/assets/fieldwork.json > prior.json`.
The page builds its citation URLs in JavaScript, so the fixture stays compact;
this script proves those constructed URLs reproduce the audited packet's saved
source URLs byte-for-byte before anything is written.
"""

from __future__ import annotations

import argparse
import json
import subprocess
from decimal import Decimal
from pathlib import Path
from typing import NotRequired, TypedDict
from urllib.parse import urlencode

# Organization kinds as published on the certified Form 470s in the December
# 2026 fieldwork snapshot. The evidence packet's dataset query does not select
# the entity type column, so the labels travel with the prior fixture.
KINDS: dict[str, str] = {
    "270007901": "School",
    "270008382": "School District",
    "270007470": "Library System",
    "270008379": "School District",
    "270008327": "School",
    "270004483": "School District",
    "270008160": "School District",
    "270007939": "School",
    "270007829": "School District",
    "270000466": "School District",
    "270007987": "Library",
    "270007184": "School District",
    "270007964": "School District",
    "270005454": "School District",
    "270007234": "Library",
    "270007593": "School District",
    "270007722": "School District",
    "270007500": "School District",
    "270006584": "School District",
    "270007164": "School District",
    "270007667": "School District",
    "270006995": "School District",
    "270006542": "School District",
    "270007597": "School District",
    "270000878": "School District",
    "270007567": "School District",
    "270007577": "School District",
    "270004473": "School District",
    "270004494": "School District",
    "270007432": "School District",
}

APPLICATIONS = 30
DOCUMENT_APPLICATIONS = 20
DOCUMENTS = 54
FUNDING_RECORDS = 56
FUNDING_ENTITIES = 28
# 23 applicants hold at least one record listing 30 June 2027 as its end date.
JUNE_ENDING_ENTITIES = 23
TOTAL_COST = Decimal("2312894.40")

KLEIN = "270000466"
KLEIN_COST = "379276.44"
KLEIN_DOCUMENTS = 9
KLEIN_PROPOSALS_DUE = "2027-01-15T14:00:00-06:00"
KLEIN_QUESTIONS_DUE = "2026-12-17T17:00:00-06:00"
KLEIN_ALLOWABLE = "2027-01-08"
KLEIN_EVIDENCE_PAGES = 2

# The exact saved dataset queries the page reconstructs per record. The funding
# select mirrors the audited packet so a citation covers the cost claim too.
REQUEST_SELECT = [
    "application_number",
    "billed_entity_number",
    "certified_date_time",
    "allowable_contract_date",
    "rfp_identifier",
    "rfp_documents",
]
FUNDING_SELECT = [
    "funding_request_number",
    "ben",
    "form_version",
    "funding_year",
    "form_471_frn_status_name",
    "spin_name",
    "contract_expiration_date",
    "has_voluntary_extension",
    "total_pre_discount_costs",
    "funding_commitment_request",
    "total_authorized_disbursement",
]


class Attachment(TypedDict):
    """One RFP attachment as saved in the audited packet."""

    file: str
    posted: str
    url: str


class FundedRequest(TypedDict):
    """One matched FY 2026 funding request as saved in the audited packet."""

    frn: str
    provider: str
    pre_discount_usd: str
    contract_end: str
    voluntary_extension: str
    source: str


class Timeline(TypedDict):
    """Dates read in Klein ISD's original documents, with page citations."""

    questions_due: str
    proposals_due: str
    evidence: list[str]
    check_amendments_at: str


class PacketRow(TypedDict):
    """One Texas application in the audited evidence packet."""

    applicant: str
    ben: str
    form470: str
    certified: str
    first_allowable_contract_date: str
    application_pdf: str
    request_source: str
    attachments: list[Attachment]
    fy2026_pre_discount_usd: str | None
    fy2026_funded_requests: list[FundedRequest]
    original_timeline: NotRequired[Timeline]


class Evidence(TypedDict):
    observed: str
    results: list[PacketRow]


class PriorRow(TypedDict):
    """The fields the rebuild carries over from the prior fixture."""

    application: str
    url: str


class Prior(TypedDict):
    observed: str
    employer: str
    board: str
    listings: int
    jobs: list[dict[str, object]]
    requests: list[PriorRow]


class FixtureRow(TypedDict, total=False):
    """One published application row in docs/assets/fieldwork.json."""

    applicant: str
    kind: str
    ben: str
    application: str
    certified: str
    url: str
    allowable: str
    documents: list[Attachment]
    cost: str
    timeline: Timeline


class FundingLine(TypedDict):
    """One published FY 2026 funding record in docs/assets/fieldwork.json."""

    ben: str
    provider: str
    expiration: str
    extension: str
    frn: str
    cost: str


class Fixture(TypedDict):
    observed: str
    employer: str
    board: str
    listings: int
    jobs: list[dict[str, object]]
    requests: list[FixtureRow]
    funding: list[FundingLine]


def request_url(application: str) -> str:
    """The saved request citation, exactly as the evidence packet stored it."""
    query = urlencode({"$select": ",".join(REQUEST_SELECT), "application_number": application})
    return f"https://datahub.usac.org/resource/jt8s-3q52.json?{query}"


def funding_url(frn: str) -> str:
    """The saved funding-record citation, exactly as the evidence packet stored it."""
    query = urlencode(
        {
            "$select": ",".join(FUNDING_SELECT),
            "funding_request_number": frn,
            "form_version": "Current",
        }
    )
    return f"https://datahub.usac.org/resource/qdmp-ygft.json?{query}"


def build(evidence: Evidence, prior: Prior) -> Fixture:
    """Return the enriched fixture, or raise ValueError on any disagreement."""
    results = evidence["results"]
    if len(results) != APPLICATIONS:
        raise ValueError(f"expected {APPLICATIONS} applications, packet has {len(results)}")
    by_application = {row["form470"]: row for row in results}
    if len(by_application) != APPLICATIONS:
        raise ValueError("duplicate Form 470 numbers in the evidence packet")
    if set(by_application) != set(KINDS):
        raise ValueError("Form 470 numbers do not match the carried-over kind labels")
    prior_links = {row["application"]: row["url"] for row in prior["requests"]}
    if set(prior_links) != set(by_application):
        raise ValueError("the prior fixture covers different applications")

    requests: list[FixtureRow] = []
    documents_total = 0
    cost_total = Decimal("0")
    for row in results:  # packet order: highest prior cost first
        application = row["form470"]
        funded = row["fy2026_funded_requests"]
        cost = row["fy2026_pre_discount_usd"]
        line_cost = sum((Decimal(f["pre_discount_usd"]) for f in funded), Decimal("0"))
        app_cost = Decimal(cost) if cost else Decimal("0")
        if line_cost != app_cost:
            raise ValueError(
                f"{row['applicant']}: funding lines sum to {line_cost}, not {app_cost}"
            )
        cost_total += app_cost
        if request_url(application) != row["request_source"]:
            raise ValueError(
                f"{application}: reconstructed request citation differs from the packet"
            )
        documents: list[Attachment] = [
            {"file": a["file"], "posted": a["posted"], "url": a["url"]}
            for a in row["attachments"]
        ]
        if not all(doc["url"].startswith("https://publicdata.usac.org/") for doc in documents):
            raise ValueError(f"{row['applicant']}: attachment is not a saved USAC link")
        documents_total += len(documents)
        entry: FixtureRow = {
            "applicant": row["applicant"],
            "kind": KINDS[application],
            "ben": row["ben"],
            "application": application,
            "certified": row["certified"],
            "url": row["application_pdf"],
            "allowable": row["first_allowable_contract_date"],
        }
        if documents:
            entry["documents"] = documents
        if cost:
            entry["cost"] = cost
        timeline = row.get("original_timeline")
        if timeline:
            entry["timeline"] = timeline
        if entry["url"] != prior_links[application]:
            raise ValueError(f"{application}: Form 470 link changed against the prior fixture")
        if not entry["url"].startswith("https://publicdata.usac.org/"):
            raise ValueError(f"{row['applicant']}: Form 470 is not a saved USAC link")
        if not "2026-12-08" <= entry["certified"] <= "2026-12-14":
            raise ValueError(f"{row['applicant']}: certified date outside the saved window")
        requests.append(entry)

    if cost_total != TOTAL_COST:
        raise ValueError(f"pre-discount costs sum to {cost_total}, not {TOTAL_COST}")
    documented = sum(1 for r in requests if r.get("documents"))
    if documents_total != DOCUMENTS or documented != DOCUMENT_APPLICATIONS:
        raise ValueError(
            f"expected {DOCUMENT_APPLICATIONS} applications with {DOCUMENTS} documents"
        )

    klein = next(r for r in requests if r["application"] == KLEIN)
    timeline = klein.get("timeline")
    if (
        klein.get("cost") != KLEIN_COST
        or len(klein.get("documents") or []) != KLEIN_DOCUMENTS
        or klein["allowable"] != KLEIN_ALLOWABLE
    ):
        raise ValueError("Klein ISD row drifted from the audited packet")
    if timeline is None:
        raise ValueError("Klein ISD timeline is missing from the audited packet")
    if (
        timeline["proposals_due"] != KLEIN_PROPOSALS_DUE
        or timeline["questions_due"] != KLEIN_QUESTIONS_DUE
        or len(timeline["evidence"]) != KLEIN_EVIDENCE_PAGES
    ):
        raise ValueError("Klein ISD deadline evidence drifted from the audited packet")
    cited = [url.split("#", 1) for url in timeline["evidence"]]
    bases = [base for base, _ in cited]
    fragments = [fragment for _, fragment in cited]
    if len(set(bases)) != KLEIN_EVIDENCE_PAGES or len(set(fragments)) != KLEIN_EVIDENCE_PAGES:
        raise ValueError("Klein ISD page citations must cite two different pages")
    if not all(base in {doc["url"] for doc in klein["documents"]} for base in bases):
        raise ValueError("Klein ISD page citations must point at saved attachments")

    funding: list[FundingLine] = []
    for row in results:
        for funded_request in row["fy2026_funded_requests"]:
            if funding_url(funded_request["frn"]) != funded_request["source"]:
                raise ValueError(
                    f"{funded_request['frn']}: funding citation differs from the packet"
                )
            funding.append(
                {
                    "ben": row["ben"],
                    "provider": funded_request["provider"],
                    "expiration": funded_request["contract_end"],
                    "extension": funded_request["voluntary_extension"],
                    "frn": funded_request["frn"],
                    "cost": funded_request["pre_discount_usd"],
                }
            )
    entities = {line["ben"] for line in funding}
    if len(funding) != FUNDING_RECORDS or len({line["frn"] for line in funding}) != FUNDING_RECORDS:
        raise ValueError(f"expected {FUNDING_RECORDS} unique funding records")
    june = {line["ben"] for line in funding if line["expiration"] == "2027-06-30"}
    if len(entities) != FUNDING_ENTITIES or len(june) != JUNE_ENDING_ENTITIES:
        raise ValueError("funding match profile changed against the audited counts")
    if not entities <= {r["ben"] for r in requests}:
        raise ValueError("a funding record references an applicant outside the saved window")

    return {
        "observed": evidence["observed"][:10],
        "employer": prior["employer"],
        "board": prior["board"],
        "listings": prior["listings"],
        "jobs": prior["jobs"],
        "requests": requests,
        "funding": funding,
    }


def head_prior(repo: str) -> Prior:
    """The prior fixture as committed, for rebuilding from a clean checkout."""
    text = subprocess.run(
        ["git", "-C", repo, "show", "HEAD:docs/assets/fieldwork.json"],
        check=True, capture_output=True, text=True,
    ).stdout
    return json.loads(text)  # type: ignore[no-any-return]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--evidence", type=Path, required=True, help="audited Texas-evidence.json")
    parser.add_argument(
        "--prior", type=Path, required=True,
        help="fieldwork.json to carry kind and story from",
    )
    parser.add_argument("--out", type=Path, default=Path("docs/assets/fieldwork.json"))
    args = parser.parse_args()

    evidence: Evidence = json.loads(args.evidence.read_text())
    prior: Prior = json.loads(args.prior.read_text())
    fixture = build(evidence, prior)
    args.out.write_text(json.dumps(fixture, indent=2, ensure_ascii=False) + "\n")
    cost = sum((Decimal(r["cost"]) for r in fixture["requests"] if r.get("cost")), Decimal("0"))
    print(
        f"wrote {args.out}: {len(fixture['requests'])} applications, "
        f"{sum(len(r.get('documents') or []) for r in fixture['requests'])} documents, "
        f"{len(fixture['funding'])} funding records, ${cost} pre-discount"
    )


if __name__ == "__main__":
    main()
