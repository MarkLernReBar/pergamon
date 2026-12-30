"""Assess an external reader's verbatim passages locally, without verifying identity."""

from __future__ import annotations

import hashlib
import re
from datetime import datetime
from typing import Literal
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

__all__ = ["WebAssessment", "WebMatch", "WebObservation", "assess_web"]

# Passage limit generous enough for full printed web pages and multi-section bios.
_MAX_EXCERPT = 50_000

_PUBLIC_SCHEMES = frozenset({"http", "https"})

# A dotted DNS name with at least two labels and an alphabetic top label.
_DOMAIN = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}$")

# A printed email address.  The lookbehind refuses a partial read of a local
# part that starts inside a word (``jörg@example.com`` must not surface as
# ``rg@example.com``); the lookahead refuses a domain that merely prefixes a
# longer token (``user@mit.edu3`` must not surface as ``user@mit.edu``).
_EMAIL = re.compile(
    r"(?<![\w._%+\-])"
    r"[A-Za-z0-9_%+\-]+(?:\.[A-Za-z0-9_%+\-]+)*"
    r"@"
    r"[A-Za-z0-9\-]+(?:\.[A-Za-z0-9\-]+)*\.[A-Za-z]{2,}"
    r"(?!\w)"
)


def _aware(value: datetime, field: str) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(f"{field} must be an aware datetime with an explicit UTC offset")
    return value


def _validate_url(url: str) -> None:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in _PUBLIC_SCHEMES:
        raise ValueError("url must use http or https")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("url must not carry credentials")
    host = parsed.hostname or ""
    if not host or "." not in host.rstrip(".") or any(c.isspace() for c in url):
        raise ValueError("url must carry a dotted public host")
    if host.rstrip(".").endswith((".localhost", ".internal", ".local")) or not (
        host.rstrip(".").rsplit(".", 1)[-1].isalpha()
    ):
        raise ValueError("url must point at a publicly reachable host")


def _host_of(url: str) -> str:
    host = urlparse(url).hostname or ""
    return host.rstrip(".")


def _digest_of(url: str, observed_at: datetime, excerpt: str) -> str:
    payload = "\x1f".join((url, observed_at.isoformat(), excerpt))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class WebObservation(BaseModel):
    """One supplied page excerpt plus the provenance needed to judge it.

    ``excerpt`` is ONE verbatim, bounded, contiguous passage of the original
    page, stored untouched: no trimming, no case folding, no repair.  ``host``
    and ``digest`` are derived rather than asserted — the lowercased page host
    and a stable SHA-256 digest over URL, observation time and excerpt — so
    provenance is preserved and repeated observations of the same capture stay
    comparable regardless of an optional ``published_at``.
    """

    model_config = ConfigDict(extra="forbid")

    url: str
    observed_at: datetime
    excerpt: str = Field(min_length=1, max_length=_MAX_EXCERPT)
    published_at: datetime | None = None
    host: str = ""
    digest: str = ""
    origin: Literal["external"] = "external"

    @field_validator("url")
    @classmethod
    def _url_is_public(cls, value: str) -> str:
        _validate_url(value)
        return value

    @field_validator("observed_at")
    @classmethod
    def _observed_is_aware(cls, value: datetime) -> datetime:
        return _aware(value, "observed_at")

    @field_validator("published_at")
    @classmethod
    def _published_is_aware(cls, value: datetime | None) -> datetime | None:
        return None if value is None else _aware(value, "published_at")

    @field_validator("excerpt")
    @classmethod
    def _excerpt_is_a_passage(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("excerpt must be a non-empty passage")
        return value

    @model_validator(mode="after")
    def _derive_provenance(self) -> WebObservation:
        """Derive, never accept: host and digest are always recomputed from the
        supplied evidence, so provenance cannot drift from what was given."""
        self.host = _host_of(self.url)
        self.digest = _digest_of(self.url, self.observed_at, self.excerpt)
        return self


class WebMatch(BaseModel):
    """One plausible name-plus-mailbox co-occurrence, with exact provenance.

    ``value`` is the email address exactly as printed.  ``name_start`` /
    ``name_end`` and ``email_start`` / ``email_end`` are Python character
    offsets into the untouched ``excerpt`` (end exclusive), so
    ``excerpt[name_start:name_end]`` and ``excerpt[email_start:email_end]``
    reproduce the printed text.  ``employer_domain``, ``page_host`` and
    ``mail_domain`` are kept separate on purpose: the caller, not this module,
    decides whether the mailbox belongs to the person and to the current
    employer.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    origin: Literal["external"] = "external"
    value: str
    employer_domain: str | None
    page_host: str
    mail_domain: str
    observed_at: datetime
    published_at: datetime | None
    url: str
    excerpt: str
    name_start: int
    name_end: int
    email_start: int
    email_end: int
    digest: str


class WebAssessment(BaseModel):
    """The offline verdict over supplied observations.

    ``candidate``: exactly one distinct mailbox survived every enforced check.
    ``ambiguous``: several distinct mailboxes remain plausible — every
    candidate is listed, none is picked.  ``unresolved``: nothing qualified
    (no co-occurrence, a refused host or mailbox family, no name to attribute
    with).  No state asserts verification; the caller assesses identity,
    current employer and mailbox.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    state: Literal["candidate", "unresolved", "ambiguous"]
    matches: list[WebMatch]
    notes: list[str] = Field(default_factory=list)


def _normalize_domain(domain: str | None) -> str | None:
    """Lowercase and validate the employer domain; blank means not supplied."""
    if domain is None:
        return None
    cleaned = domain.strip().rstrip(".").lower()
    if not cleaned:
        return None
    if not _DOMAIN.fullmatch(cleaned):
        raise ValueError("domain must be a dotted DNS name such as 'mit.edu' (punycode for IDN)")
    return cleaned


def _related(candidate: str, domain: str) -> bool:
    return candidate == domain or candidate.endswith("." + domain)


def _name_pattern(name: str) -> re.Pattern[str]:
    """Whole-name occurrence: every word, in order, separated by any run of
    whitespace, not embedded in a longer word.  Offsets stay in the original
    excerpt because only whitespace runs are generalized."""
    parts = [re.escape(part) for part in name.split()]
    return re.compile(r"(?<!\w)" + r"\s+".join(parts) + r"(?!\w)", re.IGNORECASE)


def assess_web(
    observations: list[WebObservation],
    *,
    person_name: str | None,
    domain: str | None,
    require_domain_host: bool = False,
) -> WebAssessment:
    """A name and address must occur in the same supplied passage."""
    if not observations:
        return WebAssessment(state="unresolved", matches=[], notes=["no observations supplied"])
    collapsed_name = " ".join(person_name.split()) if person_name else ""
    if not collapsed_name:
        return WebAssessment(
            state="unresolved",
            matches=[],
            notes=["no person name supplied: a mailbox cannot be attributed to a person"],
        )
    employer = _normalize_domain(domain)
    name_pattern = _name_pattern(collapsed_name)

    matches: list[WebMatch] = []
    seen: set[str] = set()
    skipped_hosts = 0
    external_host_matches = 0
    name_seen = False
    mailbox_refused = 0

    for observation in observations:
        page_host = observation.host
        off_domain_host = employer is not None and not _related(page_host, employer)
        if off_domain_host and require_domain_host:
            skipped_hosts += 1
            continue
        name_occurrence = name_pattern.search(observation.excerpt)
        if name_occurrence is None:
            continue
        name_seen = True
        for email_match in _EMAIL.finditer(observation.excerpt):
            start, end = sorted((name_occurrence.start(), email_match.start()))
            if re.search(r"\n\s*\n", observation.excerpt[start:end]):
                continue
            value = email_match.group(0)
            mail_domain = value.rsplit("@", 1)[1].lower()
            if employer is not None and not _related(mail_domain, employer):
                mailbox_refused += 1
                continue
            key = value.casefold()
            if key in seen:
                continue
            seen.add(key)
            if off_domain_host:
                external_host_matches += 1
            matches.append(
                WebMatch(
                    value=value,
                    employer_domain=employer,
                    page_host=page_host,
                    mail_domain=mail_domain,
                    observed_at=observation.observed_at,
                    published_at=observation.published_at,
                    url=observation.url,
                    excerpt=observation.excerpt,
                    name_start=name_occurrence.start(),
                    name_end=name_occurrence.end(),
                    email_start=email_match.start(),
                    email_end=email_match.end(),
                    digest=observation.digest,
                )
            )

    notes: list[str] = []
    if skipped_hosts:
        assert employer is not None
        notes.append(
            f"{skipped_hosts} of {len(observations)} observations skipped: "
            f"page host outside the {employer} family"
        )
    if external_host_matches:
        assert employer is not None
        notes.append(
            f"{external_host_matches} match(es) sourced from a third-party page host "
            f"outside the {employer} family"
        )
    if not matches:
        if not name_seen:
            notes.append("no supplied passage contains the full name")
        elif mailbox_refused:
            assert employer is not None
            notes.append(f"every mailbox printed beside the name is outside the {employer} family")
        else:
            notes.append("no mailbox is printed in any passage that carries the full name")
    if employer is None:
        notes.append("employer domain not supplied: the mailbox family is unverified")
    if len(matches) > 1:
        notes.append(
            f"{len(matches)} distinct mailboxes co-occur with the name: "
            "the caller must assess which belongs to the person"
        )

    matches.sort(key=lambda match: (match.value.casefold(), match.observed_at, match.page_host))
    state: Literal["candidate", "unresolved", "ambiguous"]
    if not matches:
        state = "unresolved"
    elif len(matches) == 1:
        state = "candidate"
    else:
        state = "ambiguous"
    return WebAssessment(state=state, matches=matches, notes=notes)
