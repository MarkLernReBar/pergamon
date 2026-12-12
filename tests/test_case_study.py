"""The landing page contains a selected, auditable example from one real run."""

import os
import sys
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import pytest

from pergamon.questions import Report

ROOT = Path(__file__).parents[1]
sys.path.insert(0, str(ROOT / "scripts" / "acceptance"))
from exhibit import QUESTION, Sample, project  # noqa: E402

RECEIPT = ROOT / "docs/benchmarks/0.4/chicago-sample.json"


def test_public_example_traces_each_signal_without_redistributing_the_cohort():
    sample = Sample.model_validate_json(RECEIPT.read_bytes())
    assert sample.question == QUESTION
    assert sample.reference.status == "partial"
    assert sample.reference.operators == 50
    assert sample.employers_checked == 4
    counts = Counter(example.kind for example in sample.examples)
    assert counts == {**sample.reference.asserted, "hiring_notice": 1}
    assert counts["hiring"] == 3 and counts["government_contract"] == 2
    used = set()
    for item in sample.examples:
        assert item.match_basis
        hits = item.fields
        assert hits[item.kind].source != hits["license_id"].source
        assert hits["account_number"].value and hits["legal_name"].value
        assert not {"address", "candidate_vendor_name", "office_address", "zip_code"} & hits.keys()
        if item.kind == "hiring_notice":
            assert "hiring" not in hits and "notice_url" in hits
        if item.kind == "hiring":
            assert "posting_url" in hits and "hiring_notice" not in hits
        for cell in hits.values():
            assert cell.confidence != "candidate" and cell.path and cell.record_id
            cite = sample.sources[cell.source]
            assert cite.attribution and cite.license and cite.upstream_status == 200
            assert cite.fetched_at.tzinfo is not None
            assert cite.source_urls and all(urlsplit(u).scheme == "https" for u in cite.source_urls)
            used.add(cell.source)
    assert used == set(range(len(sample.sources)))


@pytest.mark.skipif(not os.getenv("PERGAMON_CHICAGO_REPORT"), reason="Saved live report required")
def test_project_from_real_report_rejects_wrong_cohort_and_missing_signals():
    sample = Sample.model_validate_json(RECEIPT.read_bytes())
    actual = Report.model_validate_json(Path(os.environ["PERGAMON_CHICAGO_REPORT"]).read_bytes())
    accounts = {str(entry.fields["account_number"].value) for entry in sample.examples}
    subset = project(actual, sample.reference, accounts)
    assert {str(entry.fields["account_number"].value) for entry in subset.examples} == accounts
    for item in subset.examples:
        row = next(
            r
            for r in actual.rows
            if r.fields["account_number"].value == item.fields["account_number"].value
        )
        for key, cell in item.fields.items():
            expected = row.fields[key]
            assert cell.value == expected.value and cell.path == expected.path
            assert subset.sources[cell.source] == actual.sources[expected.source].provenance
    with pytest.raises(ValueError, match="independent register"):
        project(
            actual, sample.reference.model_copy(update={"account_set_sha256": "0" * 64}), accounts
        )
    with pytest.raises(ValueError, match="No confirmed"):
        project(actual, sample.reference, {"absent"})
