# Specification: Key-Free Work Email Discovery & Verification for Pergamon

**Status:** Proposed (not implemented in this release per scope)
**Owner:** Pergamon B2B Intelligence
**Last updated:** 2026-12-17

---

## 1. Goal and Non-Goals

### Goal
Enable an open-source, zero-API-key, agent-native pipeline in Pergamon that discovers and verifies corporate work emails for named employees with strict evidence provenance and trust calibration.

### Non-Goals
- No third-party paid email-finder or verification API keys (no Hunter, Apollo, Dropcontact, NeverBounce, ZeroBounce, etc.).
- No personal/consumer email harvesting (no `@gmail.com`, `@yahoo.com`, `@icloud.com`, etc. unless explicitly published as an official business contact in a statutory filing).
- No sending of actual email messages, tracking pixels, or outbound outreach.
- No collapsing of inferred/pattern-generated addresses into a single "verified" boolean.

---

## 2. Trust Calibration & Verification Tiers

Every email observation returned by Pergamon MUST carry an explicit `verification_tier` enum and full source provenance. Downstream UIs and agents must never present a lower tier as confirmed.

| Tier | Enum Value | Meaning | Required Evidence |
| --- | --- | --- | --- |
| 1 | `statutory` | Published in a government or regulatory filing | Official filing URL, accession/license ID, filing date, named official |
| 2 | `published_exact` | Published verbatim on a first-party or attributable public page/document/key | Exact source URL, retrieval timestamp, surrounding context binding name + domain |
| 3 | `protocol_verified` | Candidate generated from observed domain pattern and accepted by non-catch-all MX SMTP handshake | MX host, catch-all probe result (`is_catch_all=false`), SMTP `RCPT TO` code (`250`), timestamp |
| 4 | `identity_corroborated` | Candidate matched against a public cryptographic or identity directory (PGP/WKD, Gravatar, M365/Google OIDC) | Endpoint URL, hash/token match result, timestamp |
| 5 | `pattern_inferred` | Candidate generated from observed domain pattern on a catch-all or unreachable MX | Observed pattern source count (`n >= 2` published examples), `is_catch_all=true` or `smtp_unverified` |

---

## 3. Five-Stage Pipeline Architecture

```text
Input: (person_name, domain, optional company_name, optional regulatory_ids)
  │
  ├──► Stage 1: Statutory & Published-Exact Harvest (Zero Guessing)
  │      - SEC Form ADV / IAPD (CCO email)
  │      - SAM.gov Public Entity Extract (Gov/Electronic POC emails)
  │      - FCC ULS (Technical/IT contact emails)
  │      - USAC E-Rate / UK Contracts Finder / EU TED (Buyer emails)
  │      - First-party web pages (/team, /about, /press, /contact, /security.txt)
  │      - Document metadata (PDF/DOCX/XLSX Author/Creator via pypdf/openpyxl)
  │      - GitHub / GitLab public commit author headers (org repos)
  │      - PGP keyservers (keys.openpgp.org) + Web Key Directory (/.well-known/openpgpkey/)
  │
  ├──► Stage 2: Domain Email Pattern Learning
  │      - Extract local-part grammar from all Stage 1 published addresses on `domain`
  │      - Supported templates:
  │          first.last | flast | first_last | first | last | f.last | firstl | last.first | lastf
  │      - Require >= 1 exact observed example (prefer >= 2 agreeing examples)
  │      - Record conflicting patterns explicitly; never silently pick one
  │
  ├──► Stage 3: Candidate Generation & Normalization
  │      - Normalize Unicode (NFKD -> ASCII fold), strip suffixes (Jr., PhD, CPA)
  │      - Handle hyphenated surnames and common nickname variants bounded to top 3 candidates
  │      - Reject role-based prefixes (info@, sales@, support@, admin@, noreply@) for person records
  │
  ├──► Stage 4: Local Protocol & Identity Verification (Zero API Keys)
  │      - 4a. DNS Hygiene: MX lookup (DoH) + disposable-domain check + SPF/DMARC presence
  │      - 4b. Mandatory Catch-All Probe:
  │            Connect to primary MX on TCP/25 (configurable, opt-in)
  │            EHLO -> MAIL FROM:<> (null reverse-path or configured probe address)
  │            RCPT TO:<pergamon-nonexistent-<uuid>@domain>
  │            If 250 OK -> mark domain `is_catch_all = true` and SKIP candidate SMTP probing
  │      - 4c. Targeted SMTP RCPT TO (only when `is_catch_all == false`):
  │            250 -> `protocol_verified`
  │            550/551/553 -> `rejected` (hard non-existence)
  │            421/450/451/452 -> `deferred` (greylisted/rate-limited; do not retry in tight loop)
  │      - 4d. Catch-All & Identity Fallback (works even when TCP/25 is blocked or catch-all=true):
  │            - Web Key Directory (WKD): z-base-32(SHA1(local_part)) at
  │              `https://openpgpkey.<domain>/.well-known/openpgpkey/<domain>/hu/<hash>`
  │              and `https://<domain>/.well-known/openpgpkey/hu/<hash>`
  │            - Gravatar / Libravatar: HEAD `https://www.gravatar.com/avatar/<sha256(email)>?d=404`
  │              (200 OK proves an account exists for that exact email address)
  │            - Microsoft 365 / Entra ID Federation Probe (tenant/mailbox existence via
  │              public OpenID/AutoDiscover metadata where permitted)
  │
  └──► Stage 5: Evidence Ledger & Conflict Resolution
         - Emit typed `EmailEvidence` records bound to `Person` and `Organization`
         - Preserve rejected candidates and conflicts in `attributes.conflicts`
         - Never overwrite a human-confirmed or `statutory` email with an inferred one
```

---

## 4. Data Contracts (Pydantic v2, `strict` compatible)

```python
from __future__ import annotations

from datetime import datetime
from typing import Literal
from pydantic import BaseModel, Field

VerificationTier = Literal[
    "statutory",
    "published_exact",
    "protocol_verified",
    "identity_corroborated",
    "pattern_inferred",
]

SmtpOutcome = Literal[
    "accepted",
    "rejected",
    "catch_all",
    "deferred",
    "port_blocked",
    "not_attempted",
]

class DomainPatternEvidence(BaseModel, extra="forbid"):
    domain: str
    pattern: str | None = None
    sample_count: int = Field(ge=0)
    sample_sources: list[str] = Field(default_factory=list)
    conflicting_patterns: list[str] = Field(default_factory=list)
    mx_hosts: list[str] = Field(default_factory=list)
    mail_provider: str | None = None  # e.g. "Google Workspace", "Microsoft 365", "Proofpoint"
    is_disposable: bool = False
    is_catch_all: bool | None = None

class EmailCandidateResult(BaseModel, extra="forbid"):
    email: str
    person_name: str
    domain: str
    verification_tier: VerificationTier
    smtp_outcome: SmtpOutcome = "not_attempted"
    wkd_found: bool | None = None
    gravatar_found: bool | None = None
    source_urls: list[str] = Field(default_factory=list)
    retrieved_at: datetime
    notes: list[str] = Field(default_factory=list)
```

---

## 5. Operational Guardrails, Safety & Compliance

1. **Explicit Opt-In for Active SMTP Probing:**
   - Default CLI/MCP mode (`--preview`) is 100% offline.
   - Live mode runs passive/HTTPS checks (published harvest, DoH MX, WKD, Gravatar) by default.
   - Raw TCP/25 SMTP probing requires an explicit `--smtp-probe` flag (many residential/cloud networks block outbound TCP/25, and aggressive probing can trigger IP blocklists).
2. **Strict Rate Limiting & Circuit Breakers:**
   - Maximum 1 concurrent SMTP connection per MX host, minimum 2.0s spacing between `RCPT TO` commands.
   - Stop probing a domain immediately on `421`, `450`, or `554` (policy block/greylist) and record `smtp_outcome="deferred"`.
   - Maximum 5 candidate probes per person, 20 per domain per session.
3. **Never Leak Private Queries to Third Parties:**
   - Never send a person's name or candidate email to any third-party commercial SaaS API.
   - Gravatar/Libravatar checks send only a one-way cryptographic hash (SHA-256 / MD5); allow disabling via `--no-hash-checks` for strict zero-leakage environments.
4. **No Fake Confidence:**
   - If a domain is `is_catch_all=true` and no `statutory`, `published_exact`, WKD, or Gravatar match exists, the highest allowable tier is `pattern_inferred`.
   - Always expose `sample_count` and `is_catch_all` alongside the email so an agent or user can judge bounce risk before sending.

---

## 6. Planned Provider & CLI Surface (When Enabled)

- **Provider `email-pattern` (`domains.learn`):** Runs Stage 1–2 on a domain to return `DomainPatternEvidence`.
- **Provider `email-verify` (`addresses.verify`):** Runs Stage 4a–4d on a single `(person_name, domain)` or explicit email address.
- **CLI Integration:** `pergamon probe <domain> --include-emails [--smtp-probe]` and `pergamon verify-email <email> [--smtp-probe]`.
- **Tests Required Before Shipping:**
  - Unit tests with mocked DoH, WKD, Gravatar, and local mock `asyncio` SMTP server covering: non-catch-all 250 accept, 550 reject, catch-all detection short-circuit, 450 greylist backoff, and Unicode/hyphenated name normalization.
  - Contract test asserting that `is_catch_all=true` can never emit `verification_tier="protocol_verified"`.
