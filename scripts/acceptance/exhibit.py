"""Project an independently checked report onto the reviewed companies in the public example."""

from __future__ import annotations

import argparse
import hashlib
import re
from pathlib import Path
from typing import Literal

from chicago import QUESTION
from pydantic import BaseModel, Field

from pergamon.contracts import SourceProvenance
from pergamon.questions import Fact, Report


class Reconciliation(BaseModel, extra="forbid"):
    operators: int
    licenses: int
    asserted: dict[str, int]
    unresolved: dict[str, int]
    account_set_sha256: str
    status: str
    reference: str


class Example(BaseModel, extra="forbid"):
    kind: Literal["government_contract", "hiring", "hiring_notice"]
    fields: dict[str, Fact]
    match_basis: str


class Sample(BaseModel, extra="forbid"):
    question: str
    scope: str
    calls: int
    reference: Reconciliation
    employers_checked: int
    federal_checked: int
    examples: list[Example] = Field(default_factory=list)
    sources: list[SourceProvenance] = Field(default_factory=list)


_COMMON = {"legal_name", "license_id", "account_number"}
_SIGNALS = {
    "government_contract": {
        "government_contract",
        "contract_vendor_name",
        "approval_date",
        "federal_award_start",
        "federal_award_amount",
        "federal_award_currency",
        "federal_award_url",
        "federal_awarding_agency",
        "federal_recipient_name",
    },
    "hiring": {"employer_organization", "employer_office_url", "registered_trade_name"},
    "hiring_notice": {
        "hiring_notice",
        "notice_url",
        "employer_organization",
        "registered_trade_name",
        "employer_office_url",
    },
}


def project(report: Report, check: Reconciliation, accounts: set[str]) -> Sample:
    """Drop nonselected rows, raw payloads, premises, rejected candidates and unused sources."""
    identifiers = {str(r.fields["account_number"].value) for r in report.rows}
    digest = hashlib.sha256("\n".join(sorted(identifiers)).encode()).hexdigest()
    investigations = report.coverage.investigations
    if (
        report.question != QUESTION
        or report.status != check.status
        or check.account_set_sha256 != digest
        or len(identifiers) != check.operators
        or not report.coverage.exhaustive
        or any(check.asserted[k] != investigations[k].verified for k in check.asserted)
    ):
        raise ValueError("The report and the independent register check do not agree")
    output = Sample(
        question=report.question,
        scope=report.coverage.scope,
        calls=len(report.sources),
        reference=check,
        employers_checked=investigations["hiring"].checked,
        federal_checked=investigations["federal_awards"].checked,
    )
    captured: set[str] = set()
    indices: dict[int, int] = {}
    for row in report.rows:
        account = str(row.fields["account_number"].value)
        if account not in accounts:
            continue
        for key, allowed in _SIGNALS.items():
            if key not in row.fields:
                continue
            link = row.links[key]
            if link.status != "match":
                raise ValueError("An unconfirmed signal cannot be published as a match")
            item = Example(kind=key, fields={}, match_basis=link.reason)
            for name, cell in row.fields.items():
                role = key == "hiring" and re.fullmatch(r"(hiring|posting_url)(?:_\d+)?", name)
                if name not in _COMMON | allowed and not role:
                    continue
                if cell.source not in indices:
                    citation = report.sources[cell.source].provenance
                    if not citation or not citation.attribution or not citation.license:
                        raise ValueError("Missing publisher credit or terms")
                    indices[cell.source] = len(output.sources)
                    output.sources.append(citation)
                item.fields[name] = cell.model_copy(update={"source": indices[cell.source]})
            output.examples.append(item)
            captured.add(account)
    if not captured or captured != accounts:
        raise ValueError("No confirmed signal for one or more selected accounts")
    return output


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", type=Path)
    parser.add_argument("check", type=Path)
    parser.add_argument(
        "--accounts", nargs="+", required=True, help="Reviewed City account numbers"
    )
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    sample = project(
        Report.model_validate_json(args.report.read_bytes()),
        Reconciliation.model_validate_json(args.check.read_bytes()),
        set(args.accounts),
    )
    args.output.write_text(sample.model_dump_json(indent=2) + "\n")
