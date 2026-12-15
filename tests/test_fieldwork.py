"""Check the published Texas fieldwork example against the audited evidence."""

from __future__ import annotations

import importlib
import json
from decimal import Decimal
from pathlib import Path
from types import ModuleType
from urllib.parse import unquote

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUITES = ROOT / "scripts" / "acceptance"
ASSETS = ROOT / "docs" / "assets"

# Saved citations copied from the audited packet, so a rebuilt fixture or a
# changed citation builder cannot silently publish a different source link.
KLEIN_REQUEST_SOURCE = (
    "https://datahub.usac.org/resource/jt8s-3q52.json?%24select=application_number"
    "%2Cbilled_entity_number%2Ccertified_date_time%2Callowable_contract_date%2Crfp_identifier"
    "%2Crfp_documents&application_number=270000466"
)
KLEIN_FUNDING_SOURCE = (
    "https://datahub.usac.org/resource/qdmp-ygft.json?%24select=funding_request_number%2Cben"
    "%2Cform_version%2Cfunding_year%2Cform_471_frn_status_name%2Cspin_name"
    "%2Ccontract_expiration_date%2Chas_voluntary_extension%2Ctotal_pre_discount_costs"
    "%2Cfunding_commitment_request%2Ctotal_authorized_disbursement"
    "&funding_request_number=2699008509&form_version=Current"
)
KLEIN_PROPOSALS_DUE = "2027-01-15T14:00:00-06:00"
TOTAL_COST = Decimal("2312894.40")


@pytest.fixture
def fixture() -> dict:
    return json.loads((ASSETS / "fieldwork.json").read_text())


@pytest.fixture
def fieldwork(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.syspath_prepend(str(SUITES))
    return importlib.import_module("fieldwork")


def test_texas_fixture_matches_the_audited_packet(fixture: dict) -> None:
    applications = fixture["requests"]
    funding = fixture["funding"]
    assert len(applications) == len({row["ben"] for row in applications}) == 30
    assert len(funding) == len({line["frn"] for line in funding}) == 56
    entities = {line["ben"] for line in funding}
    assert entities <= {row["ben"] for row in applications} and len(entities) == 28
    june = {line["ben"] for line in funding if line["expiration"] == "2027-06-30"}
    assert len(june) == 23
    documented = [row for row in applications if row.get("documents")]
    assert len(documented) == 20
    documents = [doc for row in documented for doc in row["documents"]]
    assert len(documents) == len({doc["url"] for doc in documents}) == 54
    for row in applications:
        assert "2026-12-08" <= row["certified"] <= "2026-12-14"
        assert row["url"].startswith("https://publicdata.usac.org/")
        assert row["application"] in row["url"] and row["url"].endswith(".pdf")
        assert row["allowable"].startswith("2027-01-")
        for doc in row.get("documents") or []:
            assert doc["url"].startswith("https://publicdata.usac.org/")
            assert doc["posted"].startswith("2026-12-")
            assert unquote(doc["url"].rsplit("/", 1)[-1].split("-", 1)[1]) == doc["file"]


def test_costs_sum_once_per_application(fixture: dict) -> None:
    applications = fixture["requests"]
    priced = [row for row in applications if row.get("cost")]
    assert len(priced) == 28
    assert sum(Decimal(row["cost"]) for row in priced) == TOTAL_COST
    for row in priced:
        matched = [line for line in fixture["funding"] if line["ben"] == row["ben"]]
        assert sum(Decimal(line["cost"]) for line in matched) == Decimal(row["cost"])
    # The cost lives once on the application row; attachment entries never carry it.
    for row in applications:
        assert all("cost" not in doc for doc in row.get("documents") or [])
    assert fixture["funding"][0]["cost"] == "233283"


def test_klein_deadline_evidence_is_verifiable(fixture: dict) -> None:
    [klein] = [row for row in fixture["requests"] if row["application"] == "270000466"]
    assert klein["cost"] == "379276.44"
    assert klein["allowable"] == "2027-01-08"
    timeline = klein["timeline"]
    assert timeline["proposals_due"] == KLEIN_PROPOSALS_DUE
    assert timeline["questions_due"] == "2026-12-17T17:00:00-06:00"
    assert timeline["proposals_due"] != klein["allowable"]
    saved = {doc["url"] for doc in klein["documents"]}
    assert len(klein["documents"]) == 9
    assert len(timeline["evidence"]) == 2
    fragments = set()
    for citation in timeline["evidence"]:
        base, fragment = citation.split("#", 1)
        assert base in saved, "the cited page must be one of the saved attachments"
        assert fragment.startswith("page=")
        fragments.add(fragment)
    assert len(fragments) == 2
    assert timeline["check_amendments_at"] == "https://kleinisd.bonfirehub.com/"
    assert [row for row in fixture["requests"] if row.get("timeline")] == [klein]


def test_citations_reproduce_the_audited_urls(fieldwork: ModuleType) -> None:
    assert fieldwork.request_url("270000466") == KLEIN_REQUEST_SOURCE
    assert fieldwork.funding_url("2699008509") == KLEIN_FUNDING_SOURCE


def test_kind_labels_match_the_published_labels(fixture: dict, fieldwork: ModuleType) -> None:
    kinds = {row["application"]: row["kind"] for row in fixture["requests"]}
    assert kinds == fieldwork.KINDS


def test_employer_story_survives_the_rebuild(fixture: dict) -> None:
    assert fixture["observed"] == "2026-12-15"
    assert fixture["employer"] == "Docplanner"
    assert fixture["listings"] == 28 and len(fixture["jobs"]) == 6
    [migration] = [job for job in fixture["jobs"] if job["migration"]]
    assert migration["role"] == "Global CS Operations Manager"
    assert all(
        job["url"].startswith("https://jobs.ashbyhq.com/docplanner/") for job in fixture["jobs"]
    )
