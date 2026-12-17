"""Unified zero-key B2B account intelligence prober (`pergamon probe`).

Orchestrates live protocol, technographic, footprint, ATS, Form D, and IP-to-company
probes in parallel through Pergamon's Gateway, preserving per-signal verification tiers
and source URLs without any paid API keys.
"""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import ExecuteRequest
from pergamon.gateway import Gateway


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
    org_reporting_lines: list[dict[str, JsonValue]] = Field(default_factory=list)
    department_hiring_velocity: dict[str, int] = Field(default_factory=dict)
    private_fundings: list[dict[str, JsonValue]] = Field(default_factory=list)
    ip_attribution: dict[str, JsonValue] | None = None
    sources: list[ProbeSourceOutcome] = Field(default_factory=list)


def plan_probe(
    domain: str,
    *,
    ats: tuple[str, str] | None = None,
    company: str | None = None,
    ip: str | None = None,
    trust_url: str | None = None,
    ct_limit: int = 50,
) -> ProbePreview:
    clean = domain.strip().lower().removeprefix("https://").removeprefix("http://").split("/")[0]
    calls: list[ProbePlanCall] = [
        ProbePlanCall(provider="dns-tech", capability="records.inspect", options={"domain": clean}),
        ProbePlanCall(
            provider="ct-logs",
            capability="subdomains.search",
            options={"domain": clean, "limit": ct_limit},
        ),
        ProbePlanCall(provider="web-tech", capability="stack.detect", options={"domain": clean}),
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


async def run_probe(
    gateway: Gateway,
    preview: ProbePreview,
    *,
    fresh: bool = False,
) -> AccountProbeReport:
    async def _exec(
        call: ProbePlanCall,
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

    results = await asyncio.gather(*(_exec(c) for c in preview.calls))

    tech_index: dict[str, UnifiedTechnology] = {}
    sources: list[ProbeSourceOutcome] = []
    dmarc_policy: str | None = None
    mx_hosts: list[str] = []
    ns_hosts: list[str] = []
    subdomains_total = 0
    inferred_surfaces: dict[str, list[str]] = {}
    discovered_links: dict[str, str] = {}
    trust_center_url: str | None = None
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

    for call, data, urls, err in results:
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
        org_reporting_lines=org_reporting_lines,
        department_hiring_velocity=department_hiring_velocity,
        private_fundings=private_fundings,
        ip_attribution=ip_attribution,
        sources=sources,
    )
