"""Offline tests for web evidence: family matching, lookalike refusal, provenance, controls."""

from __future__ import annotations

from datetime import UTC, datetime

import pytest
from pydantic import ValidationError

from pergamon.web_evidence import WebAssessment, WebObservation, assess_web

OBSERVED = datetime(2024, 5, 1, 12, 0, tzinfo=UTC)
PUBLISHED = datetime(2024, 4, 20, 9, 30, tzinfo=UTC)


def observation(
    url: str,
    excerpt: str,
    *,
    observed_at: datetime | None = None,
    published_at: datetime | None = None,
) -> WebObservation:
    return WebObservation(
        url=url,
        excerpt=excerpt,
        observed_at=observed_at or OBSERVED,
        published_at=published_at,
    )


def assess(
    *observations: WebObservation,
    person_name: str | None = "Ada Lovelace",
    domain: str | None = "mit.edu",
) -> WebAssessment:
    return assess_web(
        list(observations),
        person_name=person_name,
        domain=domain,
    )


# Domain scope includes the supplied domain and its descendants only.


def test_subdomain_page_and_subdomain_mailbox() -> None:
    source = observation(
        "https://web.mit.edu/people/",
        "Contact Ada Lovelace at alice@csail.mit.edu for scheduling.",
    )
    result = assess(source)
    assert result.state == "candidate"
    match = result.matches[0]
    assert match.value == "alice@csail.mit.edu"
    assert match.employer_domain == "mit.edu"
    assert match.page_host == "web.mit.edu"
    assert match.mail_domain == "csail.mit.edu"
    assert match.url == "https://web.mit.edu/people/"
    assert match.observed_at == OBSERVED
    assert match.digest == source.digest


def test_parent_domain_page_is_allowed_when_mailbox_matches_or_filtered_when_strict() -> None:
    source = observation("https://mit.edu/news/", "Reach Ada Lovelace: ALICE@MIT.EDU.")
    # Mailbox @mit.edu is still outside explicit employer scope csail.mit.edu.
    assert assess(source, domain="csail.mit.edu").state == "unresolved"


def test_name_and_mailbox_in_separate_paragraphs() -> None:
    source = observation("https://mit.edu/people/", "Ada Lovelace\n\nBob Smith abc@mit.edu")
    assert assess(source).state == "unresolved"


def test_off_domain_page_with_matching_mailbox_is_surfaced_with_note() -> None:
    source = observation(
        "https://www.mit.edu/news/",
        "Reach Ada Lovelace: ALICE@CSAIL.MIT.EDU.",
    )
    result = assess(source, domain="csail.mit.edu")
    assert result.state == "candidate"
    assert result.matches[0].value == "ALICE@CSAIL.MIT.EDU"
    assert result.matches[0].page_host == "www.mit.edu"
    assert result.matches[0].employer_domain == "csail.mit.edu"
    assert any("third-party page host" in note for note in result.notes)

    strict = assess_web(
        [source], person_name="Ada Lovelace", domain="csail.mit.edu", require_domain_host=True
    )
    assert strict.state == "unresolved"
    assert any("outside the csail.mit.edu family" in note for note in strict.notes)


def test_deep_subdomain_mailbox_stays_in_family() -> None:
    source = observation(
        "https://web.mit.edu/directory",
        "Ada Lovelace — alice@a.b.csail.mit.edu",
    )
    result = assess(source)
    assert result.state == "candidate"
    assert result.matches[0].mail_domain == "a.b.csail.mit.edu"


def test_equal_domain_page_and_mailbox() -> None:
    source = observation(
        "https://mit.edu/people",
        "Ada Lovelace, alice@mit.edu, room 32-Gxxx.",
    )
    result = assess(source)
    assert result.state == "candidate"
    assert result.matches[0].page_host == "mit.edu"
    assert result.matches[0].mail_domain == "mit.edu"


def test_trailing_dot_host_is_the_same_page() -> None:
    source = observation(
        "https://web.mit.edu./people",
        "Ada Lovelace — alice@csail.mit.edu",
    )
    result = assess(source)
    assert result.state == "candidate"
    assert result.matches[0].page_host == "web.mit.edu"


# --- lookalikes: wrong host, wrong mailbox family, homoglyphs ---


@pytest.mark.parametrize(
    "url",
    [
        "https://mit.edu.evil.com/people",
        "https://mit-news.com/people",
        "https://news.example.org/people",
        "https://csail.mit.edu.example.org/people",
    ],
)
def test_third_party_page_hosts_are_annotated_and_filtered_only_when_strict(url: str) -> None:
    source = observation(
        url,
        "Ada Lovelace — alice@csail.mit.edu",
    )
    result = assess(source)
    assert result.state == "candidate"
    assert result.matches[0].mail_domain == "csail.mit.edu"
    assert any("third-party page host" in note for note in result.notes)

    strict = assess_web(
        [source], person_name="Ada Lovelace", domain="mit.edu", require_domain_host=True
    )
    assert strict.state == "unresolved"
    assert strict.matches == []
    assert any("outside the mit.edu family" in note for note in strict.notes)


@pytest.mark.parametrize(
    "email",
    [
        "alice@mit.edu.evil.com",
        "alice@evil-mit.edu",
        "alice@csail.mit.edu.example.org",
        "alice@mitedu.com",
    ],
)
def test_lookalike_mail_domains_are_refused(email: str) -> None:
    source = observation(
        "https://web.mit.edu/people/",
        f"Ada Lovelace — {email}",
    )
    result = assess(source)
    assert result.state == "unresolved"
    assert result.matches == []
    assert any("outside the mit.edu family" in note for note in result.notes)


def test_homoglyph_local_part_is_not_read_as_a_partial_address() -> None:
    source = observation(
        "https://web.mit.edu/people/",
        "Ada Lovelace — jörn@mit.edu",
    )
    result = assess(source)
    assert result.state == "unresolved"
    assert result.matches == []


def test_unicode_host_does_not_match_the_ascii_family_when_strict() -> None:
    source = observation(
        "https://mït.edu/people",
        "Ada Lovelace — alice@csail.mit.edu",
    )
    strict = assess_web(
        [source], person_name="Ada Lovelace", domain="mit.edu", require_domain_host=True
    )
    assert strict.state == "unresolved"
    assert strict.matches == []


# --- provenance: verbatim excerpt, exact value, offsets, stable digest ---


def test_excerpt_is_stored_untouched_and_offsets_reproduce_the_printed_text() -> None:
    excerpt = "  Profile: Dr. ADA LOVELACE  writes from alice@CSAIL.MIT.EDU today."
    source = observation("https://web.mit.edu/a", excerpt)
    assert source.excerpt == excerpt
    result = assess(source)
    assert result.state == "candidate"
    match = result.matches[0]
    assert match.excerpt == excerpt
    assert match.value == "alice@CSAIL.MIT.EDU"
    assert excerpt[match.name_start : match.name_end] == "ADA LOVELACE"
    assert excerpt[match.email_start : match.email_end] == "alice@CSAIL.MIT.EDU"
    assert match.mail_domain == "csail.mit.edu"


def test_name_offsets_point_at_the_first_occurrence() -> None:
    excerpt = "Ada Lovelace met Ada Lovelace's students; mail alice@mit.edu."
    source = observation("https://web.mit.edu/a", excerpt)
    result = assess(source)
    match = result.matches[0]
    assert excerpt[match.name_start : match.name_end] == "Ada Lovelace"
    assert match.name_start == 0


def test_whitespace_inside_the_name_still_matches_in_one_passage() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Professor\nAda  Lovelace can be reached at alice@csail.mit.edu.",
    )
    result = assess(source)
    assert result.state == "candidate"
    match = result.matches[0]
    assert source.excerpt[match.name_start : match.name_end] == "Ada  Lovelace"


def test_digest_is_stable_and_ignores_publication_date() -> None:
    first = observation("https://web.mit.edu/a", "Ada Lovelace alice@mit.edu")
    again = observation("https://web.mit.edu/a", "Ada Lovelace alice@mit.edu")
    assert first.digest == again.digest
    assert first.host == again.host == "web.mit.edu"
    with_publication = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace alice@mit.edu",
        published_at=PUBLISHED,
    )
    assert with_publication.digest == first.digest
    changed = observation("https://web.mit.edu/a", "Ada Lovelace alice@csail.mit.edu")
    assert changed.digest != first.digest


def test_match_carries_publication_date_and_url() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace — alice@mit.edu",
        published_at=PUBLISHED,
    )
    match = assess(source).matches[0]
    assert match.published_at == PUBLISHED
    assert match.url == "https://web.mit.edu/a"


def test_uppercase_url_host_is_preserved_lowercased() -> None:
    source = observation("https://WEB.MIT.edu/a", "Ada Lovelace — alice@mit.edu")
    assert source.host == "web.mit.edu"


# --- controls: refusals the assessor must make ---


def test_name_without_mailbox_is_unresolved() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace teaches compilers."),
    )
    assert result.state == "unresolved"
    assert result.matches == []
    assert result.notes == ["no mailbox is printed in any passage that carries the full name"]


def test_mailbox_without_name_in_the_same_passage_is_unresolved() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Mail alice@csail.mit.edu for scheduling."),
    )
    assert result.state == "unresolved"
    assert result.matches == []
    assert result.notes == ["no supplied passage contains the full name"]


def test_neighbouring_blocks_are_never_joined() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace teaches compilers."),
        observation("https://web.mit.edu/b", "Mail alice@csail.mit.edu for scheduling."),
    )
    assert result.state == "unresolved"
    assert result.matches == []


def test_wrong_mail_domain_is_refused() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@gmail.com"),
    )
    assert result.state == "unresolved"
    assert result.notes == ["every mailbox printed beside the name is outside the mit.edu family"]


def test_family_conflict_is_resolved_by_refusing_the_wrong_mail_domain() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Personal mail alice@gmail.com; work mail alice@csail.mit.edu. Ada Lovelace.",
    )
    result = assess(source)
    assert result.state == "candidate"
    assert [match.value for match in result.matches] == ["alice@csail.mit.edu"]


def test_partial_name_is_not_a_full_name() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada reviewed alice@csail.mit.edu today."),
    )
    assert result.state == "unresolved"
    assert result.matches == []


def test_name_embedded_in_a_longer_word_is_not_a_full_name() -> None:
    result = assess(
        observation(
            "https://web.mit.edu/a",
            "AdaLovelace Professorship funds alice@csail.mit.edu.",
        ),
    )
    assert result.state == "unresolved"


def test_missing_person_name_refuses_everything() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@csail.mit.edu"),
        person_name=None,
    )
    assert result.state == "unresolved"
    assert result.matches == []
    assert result.notes == [
        "no person name supplied: a mailbox cannot be attributed to a person"
    ]


def test_blank_person_name_behaves_like_none() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@csail.mit.edu"),
        person_name="   ",
    )
    assert result.state == "unresolved"
    assert result.matches == []


def test_no_observations_is_unresolved() -> None:
    result = assess()
    assert result.state == "unresolved"
    assert result.matches == []
    assert result.notes == ["no observations supplied"]


def test_omitted_domain_still_yields_attributed_candidates() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace — alice@csail.mit.edu",
    )
    result = assess(source, domain=None)
    assert result.state == "candidate"
    match = result.matches[0]
    assert match.employer_domain is None
    assert match.mail_domain == "csail.mit.edu"
    assert "employer domain not supplied: the mailbox family is unverified" in result.notes


def test_omitted_domain_does_not_pick_between_two_mailboxes() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace — alice@csail.mit.edu or alice@gmail.com",
    )
    result = assess(source, domain=None)
    assert result.state == "ambiguous"
    assert sorted(match.mail_domain for match in result.matches) == [
        "csail.mit.edu",
        "gmail.com",
    ]


# --- ambiguity: multiple plausible mailboxes are surfaced, never picked ---


def test_two_mailboxes_in_one_passage_are_ambiguous() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace can be reached at alice@csail.mit.edu or alice@mit.edu.",
    )
    result = assess(source)
    assert result.state == "ambiguous"
    assert len(result.matches) == 2
    for match in result.matches:
        assert source.excerpt[match.email_start : match.email_end] == match.value
    assert any("2 distinct mailboxes" in note for note in result.notes)


def test_conflicting_mailboxes_across_observations_are_ambiguous() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@csail.mit.edu"),
        observation("https://www.mit.edu/b", "Write to Ada Lovelace: alice@mit.edu."),
    )
    assert result.state == "ambiguous"
    assert {match.value for match in result.matches} == {"alice@csail.mit.edu", "alice@mit.edu"}


def test_two_spellings_of_one_address_are_one_candidate() -> None:
    result = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — ALICE@MIT.EDU"),
        observation("https://www.mit.edu/b", "Ada Lovelace — alice@mit.edu"),
    )
    assert result.state == "candidate"
    assert [match.value for match in result.matches] == ["ALICE@MIT.EDU"]


def test_matches_are_ordered_deterministically() -> None:
    result = assess(
        observation("https://www.mit.edu/b", "Ada Lovelace — zoe@mit.edu"),
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@mit.edu"),
    )
    assert [match.value for match in result.matches] == ["alice@mit.edu", "zoe@mit.edu"]


def test_states_stay_within_the_published_vocabulary() -> None:
    single = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@mit.edu"),
    )
    none = assess()
    conflict = assess(
        observation("https://web.mit.edu/a", "Ada Lovelace — alice@mit.edu, bob@mit.edu"),
    )
    assert {single.state, none.state, conflict.state} <= {
        "candidate",
        "unresolved",
        "ambiguous",
    }
    assert {single.state, none.state, conflict.state} == {
        "candidate",
        "unresolved",
        "ambiguous",
    }
    assert single.state != "verified"


# --- input validation: public URLs, aware datetimes, bounded passages ---


@pytest.mark.parametrize(
    "url",
    [
        "ftp://web.mit.edu/people",
        "javascript:alert(1)",
        "https://user:secret@web.mit.edu/people",
        "https://user@web.mit.edu/people",
        "https://localhost/people",
        "https://intranet.local/people",
        "https://127.0.0.1/people",
        "https://192.168.1.5/people",
        "https://10.0.0.9/people",
        "https://169.254.169.254/latest",
        "https://172.16.0.1/people",
    ],
)
def test_invalid_urls_are_refused(url: str) -> None:
    with pytest.raises(ValidationError):
        observation(url, "Ada Lovelace — alice@mit.edu")


def test_naive_datetimes_are_refused() -> None:
    with pytest.raises(ValidationError):
        observation(
            "https://web.mit.edu/a",
            "Ada Lovelace — alice@mit.edu",
            observed_at=datetime(2024, 5, 1, 12, 0),
        )
    with pytest.raises(ValidationError):
        observation(
            "https://web.mit.edu/a",
            "Ada Lovelace — alice@mit.edu",
            published_at=datetime(2024, 4, 20, 9, 30),
        )


def test_excerpt_must_be_a_bounded_passage() -> None:
    with pytest.raises(ValidationError):
        observation("https://web.mit.edu/a", "")
    with pytest.raises(ValidationError):
        observation("https://web.mit.edu/a", "   \n\t  ")
    assert len(observation("https://web.mit.edu/a", "x" * 10_000).excerpt) == 10_000
    with pytest.raises(ValidationError):
        observation("https://web.mit.edu/a", "x" * 50_001)


@pytest.mark.parametrize("domain", ["mit", "mit..edu", "münchen.de", "-mit.edu", "mit.edu/x"])
def test_malformed_domain_raises(domain: str) -> None:
    with pytest.raises(ValueError, match="dotted DNS name"):
        assess(
            observation("https://web.mit.edu/a", "Ada Lovelace — alice@mit.edu"),
            domain=domain,
        )


def test_domain_is_normalized_before_matching() -> None:
    source = observation(
        "https://web.mit.edu/a",
        "Ada Lovelace — alice@csail.mit.edu",
    )
    result = assess(source, domain="  MIT.Edu. ")
    assert result.state == "candidate"
    assert result.matches[0].employer_domain == "mit.edu"


def test_extra_fields_are_refused() -> None:
    with pytest.raises(ValidationError):
        WebObservation(
            url="https://web.mit.edu/a",
            excerpt="Ada Lovelace — alice@mit.edu",
            observed_at=OBSERVED,
            page_host="evil.example",
        )
