"""Unified zero-key B2B account intelligence prober (`pergamon probe`).

Orchestrates live protocol, technographic, footprint, vertical sizing, ATS, Form D,
and IP-to-company probes in parallel through Pergamon's Gateway, preserving per-signal
verification tiers and source URLs without any paid API keys.

Supports autonomous Pass-2 follow-up:
- If the homepage exposes a Greenhouse, Lever, or Ashby board link and ``--ats`` was not
  supplied, ``run_probe`` automatically runs ``ats-intel`` against that board.
- If default subprocessor paths missed but the homepage linked to a subprocessor or trust
  page, ``run_probe`` automatically follows that discovered URL with ``trust-center``.
"""

from __future__ import annotations

import asyncio
import csv
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import ExecuteRequest
from pergamon.gateway import Gateway

_ATS_URL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("greenhouse", re.compile(r"boards(?:-api)?\.greenhouse\.io/([a-zA-Z0-9._-]+)", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/([a-zA-Z0-9._-]+)", re.I)),
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/([a-zA-Z0-9._-]+)", re.I)),
)


class ProbeRequest(BaseModel, extra="forbid", str_strip_whitespace=True):
    domain: str = Field(min_length=3, max_length=253)
    ats_provider: Literal["greenhouse", "lever", "ashby"] | None = None
    ats_board: str | None = Field(default=None, max_length=100)
    company: str | None = Field(default=None, max_length=120)
    ip: str | None = Field(default=None, max_length=64)
    trust_url: str | None = Field(default=None, max_length=512)
    ct_limit: int = Field(default=50, ge=1, le=200)
    preview: bool = Field(default=False, description="Set true for an offline preview plan.")
    fresh: bool = Field(default=False, description="Bypass cached responses.")


class ProbePlanCall(BaseModel, extra="forbid"):
    provider: str
    capability: str
    options: dict[str, JsonValue]


class ProbePreview(BaseModel, extra="forbid"):
    domain: str
    mode: Literal["preview"] = "preview"
    calls: list[ProbePlanCall]


class ProbeSourceOutcome(BaseModel, extra="forbid"):
    provider: str
    capability: str
    status: Literal["ok", "error"]
    source_urls: list[str] = Field(default_factory=list)
    error: str | None = None


class UnifiedTechnology(BaseModel, extra="forbid"):
    vendor: str
    category: str
    verification_tier: str
    signals: list[str] = Field(default_factory=list)
    providers: list[str] = Field(default_factory=list)


class AccountProbeReport(BaseModel, extra="forbid"):
    domain: str
    status: Literal["complete", "partial"]
    retrieved_at: datetime
    technology_count: int
    technologies: list[UnifiedTechnology] = Field(default_factory=list)
    dmarc_policy: str | None = None
    mx_hosts: list[str] = Field(default_factory=list)
    ns_hosts: list[str] = Field(default_factory=list)
    subdomains_total: int = 0
    inferred_surfaces: dict[str, list[str]] = Field(default_factory=dict)
    discovered_links: dict[str, str] = Field(default_factory=dict)
    trust_center_url: str | None = None
    vertical_metrics: list[dict[str, JsonValue]] = Field(default_factory=list)
    schema_org_entities: list[dict[str, JsonValue]] = Field(default_factory=list)
    org_reporting_lines: list[dict[str, JsonValue]] = Field(default_factory=list)
    department_hiring_velocity: dict[str, int] = Field(default_factory=dict)
    private_fundings: list[dict[str, JsonValue]] = Field(default_factory=list)
    ip_attribution: dict[str, JsonValue] | None = None
    auto_followed: list[str] = Field(default_factory=list)
    sources: list[ProbeSourceOutcome] = Field(default_factory=list)


def normalize_domain(raw: str) -> str:
    return (
        raw.strip()
        .lower()
        .removeprefix("https://")
        .removeprefix("http://")
        .split("/")[0]
        .split("?")[0]
        .removeprefix("www.")
    )


def detect_ats_from_links(discovered_links: dict[str, str]) -> tuple[str, str] | None:
    for url in discovered_links.values():
        for provider, pattern in _ATS_URL_PATTERNS:
            match = pattern.search(url)
            if match:
                return provider, match.group(1)
    return None


def plan_probe(
    domain: str,
    *,
    ats: tuple[str, str] | None = None,
    company: str | None = None,
    ip: str | None = None,
    trust_url: str | None = None,
    ct_limit: int = 50,
) -> ProbePreview:
    clean = normalize_domain(domain)
    calls: list[ProbePlanCall] = [
        ProbePlanCall(provider="dns-tech", capability="records.inspect", options={"domain": clean}),
        ProbePlanCall(
            provider="ct-logs",
            capability="subdomains.search",
            options={"domain": clean, "limit": ct_limit},
        ),
        ProbePlanCall(provider="web-tech", capability="stack.detect", options={"domain": clean}),
        ProbePlanCall(
            provider="page-extract",
            capability="metrics.extract",
            options={"url": f"https://{clean}/"},
        ),
        ProbePlanCall(
            provider="trust-center",
            capability="subprocessors.inspect",
            options={"domain": clean, **({"url": trust_url} if trust_url else {})},
        ),
    ]
    if ats is not None:
        ats_provider, board = ats
        calls.append(
            ProbePlanCall(
                provider="ats-intel",
                capability="board.analyze",
                options={"provider": ats_provider, "board": board},
            )
        )
    if company:
        calls.append(
            ProbePlanCall(
                provider="sec-form-d",
                capability="offerings.search",
                options={"query": company, "limit": 10},
            )
        )
    if ip:
        calls.append(
            ProbePlanCall(
                provider="ip-company",
                capability="ip.lookup",
                options={"ip": ip},
            )
        )
    return ProbePreview(domain=clean, calls=calls)


def _tier_rank(tier: str) -> int:
    order = {"statutory": 0, "published_exact": 1, "protocol_verified": 2, "inferred": 3}
    return order.get(tier, 99)


async def _exec_call(
    gateway: Gateway,
    call: ProbePlanCall,
    *,
    fresh: bool,
) -> tuple[ProbePlanCall, dict[str, JsonValue] | None, list[str], str | None]:
    try:
        res = await gateway.execute(
            ExecuteRequest(
                provider=call.provider,
                capability=call.capability,
                options=call.options,
                bypass_cache=fresh,
            ),
            request_id="probe",
        )
        data = res.data if isinstance(res.data, dict) else {}
        return call, data, list(res.provenance.source_urls), None
    except Exception as exc:
        return call, None, [], str(exc)


async def run_probe(
    gateway: Gateway,
    preview: ProbePreview,
    *,
    fresh: bool = False,
) -> AccountProbeReport:
    pass1_results = list(
        await asyncio.gather(*(_exec_call(gateway, c, fresh=fresh) for c in preview.calls))
    )

    # Determine autonomous Pass-2 follow-ups from Pass-1 discoveries.
    discovered_links_p1: dict[str, str] = {}
    trust_found_p1 = False
    had_ats_p1 = any(c.provider == "ats-intel" for c in preview.calls)
    for call, data, _urls, err in pass1_results:
        if err is not None or data is None:
            continue
        if call.provider == "web-tech":
            raw_links = data.get("discovered_links")
            if isinstance(raw_links, dict):
                discovered_links_p1 = {str(k): str(v) for k, v in raw_links.items()}
        elif call.provider == "trust-center":
            trust_found_p1 = bool(data.get("found_page"))

    followup_calls: list[ProbePlanCall] = []
    auto_followed: list[str] = []

    if not trust_found_p1:
        discovered_trust = discovered_links_p1.get("subprocessors") or discovered_links_p1.get(
            "trust"
        )
        if discovered_trust and discovered_trust.startswith("https://"):
            followup_calls.append(
                ProbePlanCall(
                    provider="trust-center",
                    capability="subprocessors.inspect",
                    options={"domain": preview.domain, "url": discovered_trust},
                )
            )
            auto_followed.append(f"trust-center:{discovered_trust}")

    if not had_ats_p1:
        detected_ats = detect_ats_from_links(discovered_links_p1)
        if detected_ats is not None:
            ats_provider, ats_board = detected_ats
            followup_calls.append(
                ProbePlanCall(
                    provider="ats-intel",
                    capability="board.analyze",
                    options={"provider": ats_provider, "board": ats_board},
                )
            )
            auto_followed.append(f"ats-intel:{ats_provider}:{ats_board}")

    all_results = pass1_results
    if followup_calls:
        pass2_results = list(
            await asyncio.gather(*(_exec_call(gateway, c, fresh=fresh) for c in followup_calls))
        )
        all_results.extend(pass2_results)

    tech_index: dict[str, UnifiedTechnology] = {}
    sources: list[ProbeSourceOutcome] = []
    dmarc_policy: str | None = None
    mx_hosts: list[str] = []
    ns_hosts: list[str] = []
    subdomains_total = 0
    inferred_surfaces: dict[str, list[str]] = {}
    discovered_links: dict[str, str] = {}
    trust_center_url: str | None = None
    vertical_metrics: list[dict[str, JsonValue]] = []
    schema_org_entities: list[dict[str, JsonValue]] = []
    org_reporting_lines: list[dict[str, JsonValue]] = []
    department_hiring_velocity: dict[str, int] = {}
    private_fundings: list[dict[str, JsonValue]] = []
    ip_attribution: dict[str, JsonValue] | None = None
    had_error = False

    def _merge_tech(
        vendor: str, category: str, tier: str, signal: str, provider: str
    ) -> None:
        key = vendor.lower()
        existing = tech_index.get(key)
        if existing is None:
            tech_index[key] = UnifiedTechnology(
                vendor=vendor,
                category=category,
                verification_tier=tier,
                signals=[signal],
                providers=[provider],
            )
            return
        if _tier_rank(tier) < _tier_rank(existing.verification_tier):
            existing.verification_tier = tier
        if signal not in existing.signals:
            existing.signals.append(signal)
        if provider not in existing.providers:
            existing.providers.append(provider)

    for call, data, urls, err in all_results:
        if err is not None or data is None:
            had_error = True
            sources.append(
                ProbeSourceOutcome(
                    provider=call.provider,
                    capability=call.capability,
                    status="error",
                    source_urls=urls,
                    error=err or "empty response",
                )
            )
            continue

        sources.append(
            ProbeSourceOutcome(
                provider=call.provider,
                capability=call.capability,
                status="ok",
                source_urls=urls,
            )
        )

        if call.provider == "dns-tech":
            raw_dmarc = data.get("dmarc_policy")
            if isinstance(raw_dmarc, str):
                dmarc_policy = raw_dmarc
            raw_mx = data.get("mx_hosts")
            if isinstance(raw_mx, list):
                mx_hosts = [str(x) for x in raw_mx]
            raw_ns = data.get("ns_hosts")
            if isinstance(raw_ns, list):
                ns_hosts = [str(x) for x in raw_ns]
            raw_techs = data.get("technologies")
            if isinstance(raw_techs, list):
                for item in raw_techs:
                    if isinstance(item, dict) and isinstance(item.get("vendor"), str):
                        _merge_tech(
                            str(item["vendor"]),
                            str(item.get("category") or "other"),
                            "protocol_verified",
                            str(item.get("signal_type") or "dns"),
                            "dns-tech",
                        )
        elif call.provider == "ct-logs":
            raw_total = data.get("total_unique_subdomains")
            if isinstance(raw_total, int) and not isinstance(raw_total, bool):
                subdomains_total = raw_total
            raw_surfaces = data.get("inferred_surfaces")
            if isinstance(raw_surfaces, dict):
                inferred_surfaces = {
                    str(k): [str(h) for h in v]
                    for k, v in raw_surfaces.items()
                    if isinstance(v, list)
                }
        elif call.provider == "web-tech":
            raw_links = data.get("discovered_links")
            if isinstance(raw_links, dict):
                discovered_links = {str(k): str(v) for k, v in raw_links.items()}
            raw_techs = data.get("technologies")
            if isinstance(raw_techs, list):
                for item in raw_techs:
                    if isinstance(item, dict) and isinstance(item.get("vendor"), str):
                        _merge_tech(
                            str(item["vendor"]),
                            str(item.get("category") or "other"),
                            "published_exact",
                            str(item.get("signal_type") or "web"),
                            "web-tech",
                        )
        elif call.provider == "page-extract":
            raw_metrics = data.get("metrics")
            if isinstance(raw_metrics, list):
                vertical_metrics = [m for m in raw_metrics if isinstance(m, dict)]
            raw_entities = data.get("schema_org_entities")
            if isinstance(raw_entities, list):
                schema_org_entities = [e for e in raw_entities if isinstance(e, dict)]
        elif call.provider == "trust-center":
            raw_page_url = data.get("page_url")
            if isinstance(raw_page_url, str):
                trust_center_url = raw_page_url
            raw_subs = data.get("subprocessors")
            if isinstance(raw_subs, list):
                for item in raw_subs:
                    if isinstance(item, dict) and isinstance(item.get("vendor"), str):
                        _merge_tech(
                            str(item["vendor"]),
                            str(item.get("category") or "other"),
                            "statutory",
                            "subprocessor",
                            "trust-center",
                        )
        elif call.provider == "ats-intel":
            raw_techs = data.get("technologies")
            if isinstance(raw_techs, list):
                for item in raw_techs:
                    if isinstance(item, dict) and isinstance(item.get("vendor"), str):
                        _merge_tech(
                            str(item["vendor"]),
                            str(item.get("category") or "other"),
                            "published_exact",
                            "ats_job_posting",
                            "ats-intel",
                        )
            raw_edges = data.get("reporting_edges")
            if isinstance(raw_edges, list):
                org_reporting_lines = [e for e in raw_edges if isinstance(e, dict)]
            raw_vel = data.get("department_hiring_velocity")
            if isinstance(raw_vel, dict):
                department_hiring_velocity = {
                    str(k): v
                    for k, v in raw_vel.items()
                    if isinstance(v, int) and not isinstance(v, bool)
                }
        elif call.provider == "sec-form-d":
            raw_filings = data.get("filings")
            if isinstance(raw_filings, list):
                private_fundings = [f for f in raw_filings if isinstance(f, dict)]
        elif call.provider == "ip-company":
            ip_attribution = data

    sorted_techs = sorted(
        tech_index.values(),
        key=lambda t: (_tier_rank(t.verification_tier), t.category, t.vendor.lower()),
    )
    return AccountProbeReport(
        domain=preview.domain,
        status="partial" if had_error else "complete",
        retrieved_at=datetime.now(UTC),
        technology_count=len(sorted_techs),
        technologies=sorted_techs,
        dmarc_policy=dmarc_policy,
        mx_hosts=mx_hosts,
        ns_hosts=ns_hosts,
        subdomains_total=subdomains_total,
        inferred_surfaces=inferred_surfaces,
        discovered_links=discovered_links,
        trust_center_url=trust_center_url,
        vertical_metrics=vertical_metrics,
        schema_org_entities=schema_org_entities,
        org_reporting_lines=org_reporting_lines,
        department_hiring_velocity=department_hiring_velocity,
        private_fundings=private_fundings,
        ip_attribution=ip_attribution,
        auto_followed=auto_followed,
        sources=sources,
    )


def plan_batch_csv(csv_path: Path, *, ct_limit: int = 50) -> list[ProbePreview]:
    """Read a UTF-8 CSV with a `domain` or `website` column into offline probe previews."""
    previews: list[ProbePreview] = []
    with csv_path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        if not reader.fieldnames:
            raise ValueError("CSV file has no header row.")
        for row in reader:
            norm = {k.strip().lower(): (v or "").strip() for k, v in row.items() if k}
            raw_domain = norm.get("domain") or norm.get("website") or ""
            if not raw_domain:
                continue
            ats_spec: tuple[str, str] | None = None
            raw_ats = norm.get("ats") or ""
            if ":" in raw_ats:
                p, b = raw_ats.split(":", 1)
                if p in ("greenhouse", "lever", "ashby") and b.strip():
                    ats_spec = (p, b.strip())
            previews.append(
                plan_probe(
                    raw_domain,
                    ats=ats_spec,
                    company=norm.get("company") or norm.get("name") or None,
                    ip=norm.get("ip") or None,
                    trust_url=norm.get("trust_url") or None,
                    ct_limit=ct_limit,
                )
            )
    if not previews:
        raise ValueError("CSV file contained no non-empty domain or website rows.")
    return previews


async def run_batch_probe(
    gateway: Gateway,
    previews: list[ProbePreview],
    *,
    concurrency: int = 3,
    fresh: bool = False,
) -> list[AccountProbeReport]:
    """Run multiple account probes with bounded concurrency and per-row isolation."""
    sem = asyncio.Semaphore(max(1, min(concurrency, 10)))

    async def _one(preview: ProbePreview) -> AccountProbeReport:
        async with sem:
            return await run_probe(gateway, preview, fresh=fresh)

    return list(await asyncio.gather(*(_one(p) for p in previews)))


def format_probe_summary(report: AccountProbeReport) -> str:
    """Compact, token-efficient plain-text brief for agent context windows."""
    lines = [
        f"# {report.domain} ({report.status})",
        f"- Technologies ({report.technology_count}): "
        + (
            ", ".join(
                f"{t.vendor} [{t.verification_tier}]" for t in report.technologies[:15]
            )
            if report.technologies
            else "none detected"
        ),
    ]
    if report.dmarc_policy or report.mx_hosts:
        mx = ", ".join(report.mx_hosts[:2]) or "none"
        lines.append(f"- Email/DNS: DMARC={report.dmarc_policy or 'none'} | MX={mx}")
    if report.trust_center_url:
        lines.append(f"- Trust Center: {report.trust_center_url}")
    if report.subdomains_total:
        surfaces = ", ".join(sorted(report.inferred_surfaces)[:8]) or "none classified"
        lines.append(f"- CT Subdomains: {report.subdomains_total} (surfaces: {surfaces})")
    if report.vertical_metrics:
        m_str = ", ".join(
            f"{m.get('metric')}={m.get('value')} ({m.get('source')})"
            for m in report.vertical_metrics[:6]
        )
        lines.append(f"- Vertical Sizing: {m_str}")
    if report.department_hiring_velocity:
        top_depts = ", ".join(
            f"{k}: {v}" for k, v in list(report.department_hiring_velocity.items())[:5]
        )
        lines.append(f"- Hiring Velocity: {top_depts}")
    if report.org_reporting_lines:
        edges = "; ".join(
            f"{e.get('role')} -> {e.get('reports_to')}" for e in report.org_reporting_lines[:5]
        )
        lines.append(f"- Org Reporting Lines: {edges}")
    if report.private_fundings:
        lines.append(f"- SEC Form D Filings: {len(report.private_fundings)}")
    if report.ip_attribution:
        org = report.ip_attribution.get("organization") or "unattributed"
        ncls = report.ip_attribution.get("network_class") or "unknown"
        lines.append(f"- IP Attribution: {org} ({ncls})")
    if report.auto_followed:
        lines.append(f"- Auto-Followed (Pass 2): {', '.join(report.auto_followed)}")
    errors = [f"{s.provider}: {s.error}" for s in report.sources if s.status == "error"]
    if errors:
        lines.append(f"- Source Errors: {'; '.join(errors)}")
    return "\n".join(lines) + "\n"


def format_probe_markdown(report: AccountProbeReport) -> str:
    """Structured Markdown account dossier with citations for file-based agent workflows."""
    lines = [
        f"# Account Dossier: {report.domain}",
        "",
        f"- **Status:** `{report.status}`",
        f"- **Retrieved:** `{report.retrieved_at.isoformat()}`",
        f"- **Technologies detected:** {report.technology_count}",
    ]
    if report.dmarc_policy:
        lines.append(f"- **DMARC policy:** `{report.dmarc_policy}`")
    if report.trust_center_url:
        lines.append(f"- **Trust / Subprocessors:** {report.trust_center_url}")
    if report.subdomains_total:
        lines.append(f"- **CT Subdomains:** {report.subdomains_total}")
    if report.auto_followed:
        lines.append(f"- **Autonomous Pass-2 Follow-Ups:** {', '.join(report.auto_followed)}")

    if report.technologies:
        lines.extend(
            [
                "",
                "## Tech Stack",
                "| Vendor | Category | Tier | Providers |",
                "| --- | --- | --- | --- |",
            ]
        )
        for t in report.technologies:
            provs = ", ".join(t.providers)
            lines.append(f"| {t.vendor} | {t.category} | `{t.verification_tier}` | {provs} |")

    if report.vertical_metrics:
        lines.extend(["", "## Vertical Sizing Metrics"])
        for m in report.vertical_metrics:
            lines.append(
                f"- **{m.get('metric')}:** `{m.get('value')} {m.get('unit')}` "
                f"(`{m.get('source')}`) — \"{m.get('excerpt')}\""
            )

    if report.department_hiring_velocity:
        lines.extend(["", "## Department Hiring Counts"])
        for dept, count in list(report.department_hiring_velocity.items())[:12]:
            lines.append(f"- {dept}: {count}")

    if report.org_reporting_lines:
        lines.extend(["", "## Stated Org-Chart Reporting Lines"])
        for edge in report.org_reporting_lines[:15]:
            lines.append(
                f"- **{edge.get('role')}** -> {edge.get('reports_to')} "
                f"([source]({edge.get('job_url')}))"
            )

    if report.private_fundings:
        lines.extend(["", "## SEC Form D Private Filings"])
        for f in report.private_fundings[:10]:
            lines.append(
                f"- {f.get('file_date')}: **{f.get('entity_name')}** (Form {f.get('form')}) — "
                f"{f.get('document_url')}"
            )

    if report.ip_attribution:
        lines.extend(
            [
                "",
                "## IP Attribution",
                f"- **Organization:** {report.ip_attribution.get('organization')}",
                f"- **Network Class:** `{report.ip_attribution.get('network_class')}`",
                f"- **Prefix / ASNs:** `{report.ip_attribution.get('prefix')}` / "
                f"`{report.ip_attribution.get('asns')}`",
            ]
        )

    lines.extend(["", "## Sources"])
    for s in report.sources:
        urls = ", ".join(s.source_urls[:2]) if s.source_urls else "none"
        err = f" — error: {s.error}" if s.error else ""
        lines.append(f"- `{s.provider}:{s.capability}` ({s.status}): {urls}{err}")

    return "\n".join(lines) + "\n"
