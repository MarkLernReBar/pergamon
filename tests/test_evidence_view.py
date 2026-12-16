"""Offline evidence view coverage: bounded projections, people, records, states.

Fixtures use invented directory data only; no real publisher or person details.
"""

from __future__ import annotations

from datetime import UTC, datetime

import pytest

from pergamon.contracts import SourceProvenance
from pergamon.errors import InvalidOptions
from pergamon.evidence_view import EvidenceView, project
from pergamon.questions import Coverage, Fact, Link, Row
from pergamon.research import Record, RecordCall, SourceResult
from pergamon.workflow_models import WorkflowReport, parse_workflow_request

RECIPE = parse_workflow_request({"workflow": "paper", "inputs": {"doi": "10.1000/view"}})
FETCHED = datetime(2026, 12, 16, 12, 0, tzinfo=UTC)
ROW_KEY = "alpha:example-plumbing"
COMPANY_A = "alpha:example-plumbing"
COMPANY_B = "beta:example-plumbing"
PERSON_ADA = "alpha:example-plumbing:p0"
PERSON_GRACE_ALPHA = "alpha:example-plumbing:p1"
PERSON_GRACE_BETA = "beta:example-plumbing:p0"
PERSON_KIM = "beta:example-plumbing:p1"


def cited(value: object, source: int, record: str, path: str, confidence: str = "direct") -> Fact:
    return Fact(value=value, source=source, record_id=record, path=path, confidence=confidence)


def listing(provider: str, attribution: str, records: list[Record]) -> SourceResult:
    return SourceResult(
        call=RecordCall(provider=provider, capability="profiles.get", options={}),
        status="ok",
        provenance=SourceProvenance(
            source_urls=[f"https://{provider}.example/listing"],
            fetched_at=FETCHED,
            upstream_status=200,
            attribution=attribution,
        ),
        records=records,
    )


def record(identifier: str, kind: str, title: str, facts: dict[str, object]) -> Record:
    return Record(
        id=identifier,
        kind=kind,  # type: ignore[arg-type]
        title=title,
        url=f"https://{identifier.split(':', 1)[0]}.example/listing",
        facts=facts,  # type: ignore[arg-type]
    )


SOURCES = [
    listing(
        "alpha",
        "Alpha Directory",
        [
            record(
                COMPANY_A,
                "organization",
                "Example Plumbing",
                {
                    "published_at": "2019-04-01",
                    "headquarters": "100 Main St, Austin, TX",
                    "website": "https://exampleplumbing.example",
                    "phone": "(512) 555-0100",
                    "rating": 4.9,
                },
            ),
            record(
                PERSON_ADA,
                "person",
                "Ada Lovelace",
                {
                    "emails": ["ada@example.example", "a.lovelace@example.example"],
                    "roles": ["Owner"],
                },
            ),
            record(
                PERSON_GRACE_ALPHA,
                "person",
                "Grace Hopper",
                {"emails": ["grace@example.example"]},
            ),
        ],
    ),
    listing(
        "beta",
        "Beta Directory",
        [
            record(COMPANY_B, "organization", "Example Plumbing Inc", {"phone": "(512) 555-0900"}),
            record(PERSON_GRACE_BETA, "person", "Grace Hopper", {"roles": ["President"]}),
            record(PERSON_KIM, "person", "Mr. Kim Chen", {}),
        ],
    ),
]

ROW = Row(
    key=ROW_KEY,
    fields={
        "title": cited("Example Plumbing", 0, COMPANY_A, "title"),
        "url": cited("https://alpha.example/listing", 0, COMPANY_A, "url"),
        "headquarters": cited("100 Main St, Austin, TX", 0, COMPANY_A, "facts.headquarters"),
        "website": cited(
            "https://exampleplumbing.example", 0, COMPANY_A, "facts.website", "corroborated"
        ),
        "alpha.title": cited("Example Plumbing", 0, COMPANY_A, "title"),
        "alpha.phone": cited("(512) 555-0100", 0, COMPANY_A, "facts.phone", "candidate"),
        "alpha.rating": cited(4.9, 0, COMPANY_A, "facts.rating", "candidate"),
        "beta.title": cited("Example Plumbing Inc", 1, COMPANY_B, "title"),
        "beta.phone": cited("(512) 555-0900", 1, COMPANY_B, "facts.phone", "candidate"),
        "contact.1.name": cited("Ada Lovelace", 0, PERSON_ADA, "title", "candidate"),
        "contact.1.emails": cited(
            ["ada@example.example", "a.lovelace@example.example"],
            0,
            PERSON_ADA,
            "facts.emails",
            "candidate",
        ),
        "contact.1.roles": cited(["Owner"], 0, PERSON_ADA, "facts.roles", "candidate"),
        "contact.1.url": cited("https://alpha.example/listing", 0, PERSON_ADA, "url", "candidate"),
        "contact.2.name": cited("Grace Hopper", 0, PERSON_GRACE_ALPHA, "title", "candidate"),
        "contact.2.emails": cited(
            ["grace@example.example"], 0, PERSON_GRACE_ALPHA, "facts.emails", "candidate"
        ),
        "contact.3.name": cited("Grace Hopper", 1, PERSON_GRACE_BETA, "title", "candidate"),
        "contact.3.roles": cited(["President"], 1, PERSON_GRACE_BETA, "facts.roles", "candidate"),
        "contact.4.name": cited("Mr. Kim Chen", 1, PERSON_KIM, "title", "candidate"),
    },
    gaps={
        "identity": "One directory listing only. No second source confirmed the site.",
        "alpha.shortened": "Clipped fields: hours",
    },
    conflicts={
        "phone": [
            cited("(512) 555-0100", 0, COMPANY_A, "facts.phone", "candidate"),
            cited("(512) 555-0900", 1, COMPANY_B, "facts.phone", "candidate"),
        ]
    },
    links={
        "beta": Link(
            status="match", reason="Same address on both listings.", fields=["title", "beta.title"]
        ),
        "contact.1.listing": Link(
            status="match",
            reason="Named on the profile. Employment and email ownership are unverified.",
            fields=["alpha.title", "contact.1.name"],
        ),
        "contact.2.listing": Link(
            status="match",
            reason="Named on the profile. Employment and email ownership are unverified.",
            fields=["alpha.title", "contact.2.name"],
        ),
        "contact.3.listing": Link(
            status="match",
            reason="Named on the profile. Employment and email ownership are unverified.",
            fields=["beta.title", "contact.3.name"],
        ),
    },
)

REPORT = WorkflowReport(
    recipe=RECIPE,
    status="partial",
    guidance="Two directory listings with disagreeing phone numbers.",
    coverage=Coverage(scope="Test directory candidate window"),
    sources=SOURCES,
    rows=[ROW],
)


def test_missing_row_raises_without_details() -> None:
    with pytest.raises(InvalidOptions, match="No row 'alpha:absent'") as error:
        project(REPORT, "alpha:absent")
    assert ROW_KEY not in str(error.value)


def test_default_projection_is_identity_only() -> None:
    view = project(REPORT, ROW_KEY)
    assert set(view.fields) == {
        "title",
        "url",
        "headquarters",
        "website",
        "alpha.title",
        "alpha.phone",
        "beta.title",
        "beta.phone",
    }
    assert not any(key.startswith("contact.") for key in view.fields)
    assert view.title == "Example Plumbing"
    assert view.site == "Alpha Directory"
    assert view.scope == "Test directory candidate window"
    assert view.key == ROW_KEY
    # The directory phone disagreement touches the projected identity fields.
    assert view.state == "ambiguous"
    assert set(view.conflicts) == {"phone"}
    assert set(view.links) == {"beta"}


def test_explicit_fields_select_exactly_and_report_absent() -> None:
    view = project(REPORT, ROW_KEY, fields=[" alpha.rating ", "title", "founded"])
    assert set(view.fields) == {"alpha.rating", "title"}
    assert view.gaps["founded"] == "Requested field is not present in this row."


def test_corroborated_field_supports_and_direct_stays_candidate() -> None:
    assert project(REPORT, ROW_KEY, fields=["website"]).state == "supported"
    assert project(REPORT, ROW_KEY, fields=["title"]).state == "candidate"


def test_conflicting_projection_is_ambiguous_with_both_alternatives() -> None:
    view = project(REPORT, ROW_KEY, fields=["alpha.phone"])
    assert view.state == "ambiguous"
    alternatives = view.conflicts["phone"]
    assert [item.value for item in alternatives] == ["(512) 555-0100", "(512) 555-0900"]
    assert alternatives[0].record_id == COMPANY_A
    assert alternatives[1].record_id == COMPANY_B


def test_person_projection_shows_only_that_person() -> None:
    view = project(REPORT, ROW_KEY, person_name="  ADA   Lovelace ")
    assert set(view.fields) == {
        "title",
        "url",
        "headquarters",
        "website",
        "alpha.title",
        "alpha.phone",
        "beta.title",
        "beta.phone",
        "contact.1.name",
        "contact.1.emails",
        "contact.1.roles",
        "contact.1.url",
    }
    # Both published email alternatives are preserved verbatim, never chosen.
    emails = view.fields["contact.1.emails"]
    assert emails.value == ["ada@example.example", "a.lovelace@example.example"]
    assert emails.confidence == "candidate"
    assert emails.provider == "alpha"
    assert emails.record_id == PERSON_ADA
    assert emails.url == "https://alpha.example/listing"
    assert emails.fetched_at == FETCHED
    assert emails.published_at is None
    # Other people never appear, not even in flags or links.
    dumped = view.model_dump_json()
    assert "grace" not in dumped.casefold()
    assert "kim chen" not in dumped.casefold()
    assert set(view.links) == {"beta", "contact.1.listing"}
    assert view.gaps["identity"].startswith("One directory listing only")
    # Only the person's own fields are judged: their claims stay candidates.
    assert view.state == "candidate"


def test_person_match_requires_the_printed_name() -> None:
    absent = project(REPORT, ROW_KEY, person_name="kim chen")
    assert absent.state == "unresolved"
    assert "person" in absent.gaps
    assert "contact.4." not in absent.model_dump_json()
    assert project(REPORT, ROW_KEY, person_name="Mr. Kim Chen").state == "candidate"


def test_person_absent_keeps_company_context_only() -> None:
    view = project(REPORT, ROW_KEY, person_name="Nobody Famous")
    assert view.state == "unresolved"
    assert view.gaps["person"] == "No contact in this row matches the requested person name."
    assert set(view.fields) == {
        "title",
        "url",
        "headquarters",
        "website",
        "alpha.title",
        "alpha.phone",
        "beta.title",
        "beta.phone",
    }


def test_person_collision_keeps_every_match_and_marks_ambiguous() -> None:
    view = project(REPORT, ROW_KEY, person_name="grace hopper")
    assert view.state == "ambiguous"
    assert "contact.2.name" in view.fields and "contact.3.name" in view.fields
    assert view.gaps["person"] == (
        "2 contacts in this row share this name; review each before use."
    )
    assert "contact.4." not in view.model_dump_json()


def test_person_with_fields_intersects_within_the_person_boundary() -> None:
    # alpha.rating is not identity context, so a person view excludes it.
    view = project(
        REPORT, ROW_KEY, person_name="ada lovelace", fields=["contact.1.emails", "alpha.rating"]
    )
    assert set(view.fields) == {"contact.1.emails"}
    with_context = project(
        REPORT, ROW_KEY, person_name="ada lovelace", fields=["contact.1.emails", "beta.title"]
    )
    assert set(with_context.fields) == {"contact.1.emails", "beta.title"}
    other = project(REPORT, ROW_KEY, person_name="ada lovelace", fields=["contact.2.emails"])
    assert other.state == "unresolved"
    assert other.fields == {}
    assert "grace" not in other.model_dump_json()


def test_record_restriction_without_person() -> None:
    view = project(REPORT, ROW_KEY, record_id=COMPANY_B)
    assert set(view.fields) == {"beta.title", "beta.phone"}
    assert all(item.record_id == COMPANY_B for item in view.fields.values())
    assert view.fields["beta.title"].provider == "beta"
    # Conflicts stay whole so no alternative is chosen automatically.
    assert [item.value for item in view.conflicts["phone"]] == [
        "(512) 555-0100",
        "(512) 555-0900",
    ]
    # A link whose cited fields fall outside the projection is dropped.
    assert view.links == {}
    assert view.state == "ambiguous"


def test_record_restriction_composes_with_person() -> None:
    view = project(REPORT, ROW_KEY, person_name="ada lovelace", record_id=PERSON_ADA)
    assert set(view.fields) == {
        "contact.1.name",
        "contact.1.emails",
        "contact.1.roles",
        "contact.1.url",
    }
    assert view.state == "candidate"
    assert view.title == "Example Plumbing"
    narrowed = project(
        REPORT,
        ROW_KEY,
        person_name="ada lovelace",
        record_id=PERSON_ADA,
        fields=["contact.1.emails"],
    )
    assert set(narrowed.fields) == {"contact.1.emails"}


def test_record_restriction_can_miss_the_person_or_the_record() -> None:
    company_only = project(REPORT, ROW_KEY, person_name="ada lovelace", record_id=COMPANY_A)
    assert company_only.state == "unresolved"
    assert company_only.gaps["person"] == "The matched contact's fields do not cite this record."
    assert "contact.1." not in company_only.model_dump_json()
    unknown = project(REPORT, ROW_KEY, record_id="alpha:missing")
    assert unknown.state == "unresolved"
    assert unknown.fields == {}
    assert unknown.gaps["record"] == "No projected field cites record alpha:missing."


def test_citations_are_compact_and_cover_every_used_source() -> None:
    view = project(REPORT, ROW_KEY)
    assert view.citations == [
        "Alpha Directory: https://alpha.example/listing (fetched 2026-12-16)",
        "Beta Directory: https://beta.example/listing (fetched 2026-12-16)",
    ]
    single = project(REPORT, ROW_KEY, fields=["title"])
    assert single.citations == [
        "Alpha Directory: https://alpha.example/listing (fetched 2026-12-16)",
        "Beta Directory: https://beta.example/listing (fetched 2026-12-16)",
    ]


def test_cited_fields_carry_provider_url_and_publish_time() -> None:
    view = project(REPORT, ROW_KEY, fields=["title", "contact.1.name"])
    company = view.fields["title"]
    assert company.provider == "alpha"
    assert company.url == "https://alpha.example/listing"
    assert company.fetched_at == FETCHED
    assert company.published_at == "2019-04-01"
    person = view.fields["contact.1.name"]
    assert person.published_at is None
    assert person.path == "title"


@pytest.mark.parametrize(
    "kwargs",
    [
        {"fields": []},
        {"fields": ["   "]},
        {"person_name": "   "},
        {"record_id": "  "},
    ],
)
def test_invalid_options_are_rejected(kwargs: dict[str, object]) -> None:
    with pytest.raises(InvalidOptions):
        project(REPORT, ROW_KEY, **kwargs)  # type: ignore[arg-type]


def test_view_round_trips_through_json() -> None:
    view = project(REPORT, ROW_KEY, person_name="ada lovelace")
    restored = EvidenceView.model_validate_json(view.model_dump_json())
    assert restored == view
