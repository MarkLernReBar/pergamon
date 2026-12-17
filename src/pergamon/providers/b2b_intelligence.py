"""Zero-key B2B intelligence providers: SEC Form D funding + ATS tech/org-chart/intent mining.

- ``sec-form-d``: Search SEC EDGAR EFTS for Reg D private placement funding rounds (Forms D & D/A).
- ``ats-intel``: Analyze public Greenhouse, Lever, or Ashby job boards to extract backend
  technographics, stated org-chart reporting lines, and department hiring velocity.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from typing import Literal
from urllib.parse import quote_plus

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Filing, Link, Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

_DEFAULT_SEC_UA = "PergamonOpenResearch/0.10 (https://github.com/MarkLernReBar/pergamon)"


class FormDSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    query: str = Field(
        min_length=2,
        max_length=120,
        description="Private issuer or fund name to search in SEC Reg D (Form D / D-A) filings.",
    )
    limit: int = Field(default=10, ge=1, le=50, description="Maximum Form D filings to return.")


class AtsIntelInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    provider: Literal["greenhouse", "lever", "ashby"] = Field(
        description="Public ATS board host: greenhouse, lever, or ashby.",
    )
    board: str = Field(
        min_length=1,
        max_length=100,
        pattern=r"^[a-zA-Z0-9._-]+$",
        description="Public board slug (for example, 'stripe' or 'linear').",
    )
    max_jobs: int = Field(
        default=100,
        ge=1,
        le=300,
        description="Maximum open postings to analyze for tech stack and reporting lines.",
    )


# (regex_pattern, technology_name, category)
_ATS_TECH_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    (r"\bsnowflake\b", "Snowflake", "data_warehouse"),
    (r"\bdatabricks\b", "Databricks", "data_warehouse"),
    (r"\bbigquery\b", "Google BigQuery", "data_warehouse"),
    (r"\bredshift\b", "Amazon Redshift", "data_warehouse"),
    (r"\bkubernetes\b|\bk8s\b", "Kubernetes", "cloud_infra"),
    (r"\bterraform\b", "Terraform", "cloud_infra"),
    (r"\baws\b|\bamazon web services\b", "Amazon Web Services", "cloud_infra"),
    (r"\bgcp\b|\bgoogle cloud\b", "Google Cloud Platform", "cloud_infra"),
    (r"\bazure\b", "Microsoft Azure", "cloud_infra"),
    (r"\bkafka\b", "Apache Kafka", "data_infra"),
    (r"\bairflow\b", "Apache Airflow", "data_infra"),
    (r"\bdbt\b", "dbt", "data_infra"),
    (r"\bfivetran\b", "Fivetran", "data_infra"),
    (r"\bspark\b|\bpyspark\b", "Apache Spark", "data_infra"),
    (r"\bpostgres(?:ql)?\b", "PostgreSQL", "database"),
    (r"\bredis\b", "Redis", "database"),
    (r"\bmongodb\b", "MongoDB", "database"),
    (r"\bclickhouse\b", "ClickHouse", "database"),
    (r"\bdatadog\b", "Datadog", "observability"),
    (r"\bgrafana\b", "Grafana", "observability"),
    (r"\bsentry\b", "Sentry", "observability"),
    (r"\bsalesforce\b", "Salesforce", "crm_marketing"),
    (r"\bhubspot\b", "HubSpot", "crm_marketing"),
    (r"\bmarketo\b", "Adobe Marketo", "crm_marketing"),
    (r"\bsegment\b", "Segment", "analytics"),
    (r"\blooker\b", "Looker", "bi_analytics"),
    (r"\btableau\b", "Tableau", "bi_analytics"),
    (r"\bstripe\b", "Stripe", "payments"),
    (r"\bokta\b", "Okta", "identity_security"),
    (r"\bzendesk\b", "Zendesk", "support"),
    (r"\bintercom\b", "Intercom", "support"),
    (r"\bgong\b", "Gong", "sales_tech"),
    (r"\boutreach\.io\b|\bsalesloft\b", "Sales Engagement (Outreach/Salesloft)", "sales_tech"),
    (r"\bnetsuite\b", "Oracle NetSuite", "hr_finance"),
    (r"\bworkday\b", "Workday", "hr_finance"),
    (r"\bpytorch\b", "PyTorch", "ai_ml"),
    (r"\blangchain\b|\blanggraph\b", "LangChain / LangGraph", "ai_ml"),
    (r"\btypescript\b", "TypeScript", "language"),
    (r"\bpython\b", "Python", "language"),
    (r"\bgolang\b|\bgo\s+(?:engineer|developer|backend)\b", "Go", "language"),
    (r"\brust\b", "Rust", "language"),
    (r"\breact\b", "React", "frontend"),
    (r"\bnext\.js\b|\bnextjs\b", "Next.js", "frontend"),
    (r"\bdjango\b", "Django", "backend"),
    (r"\bfastapi\b", "FastAPI", "backend"),
    (r"\bgraphql\b", "GraphQL", "backend"),
)

# Extracts stated reporting relationships from job descriptions:
# e.g. "Reports to the VP of Engineering", "Reporting directly to our Chief Revenue Officer"
_REPORTING_LINE_RE = re.compile(
    r"\breport(?:s|ing)\s+(?:directly\s+)?to\s+(?:the\s+|our\s+)?"
    r"((?:Chief\s+[A-Za-z]+\s+Officer|CEO|CFO|CTO|CRO|COO|CMO|CISO|CPO|"
    r"(?:EVP|SVP|VP|Vice\s+President|Head|Director|Senior\s+Director|Managing\s+Director|Manager)"
    r"(?:\s+of\s+[A-Za-z0-9 &/-]{2,45})?))",
    re.I,
)


def _strip_html(raw: str) -> str:
    if "<" not in raw:
        return raw
    return BeautifulSoup(raw, "html.parser").get_text(" ", strip=True)


def _edgar_doc_url(cik: str, accession: str, filename: str) -> str:
    cik_int = cik.lstrip("0") or "0"
    acc_nodash = accession.replace("-", "")
    return f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{filename}"


class SecFormDAdapter(SourceAdapter):
    """Search SEC EDGAR Reg D private funding filings (Forms D and D/A) with zero API keys."""

    provider_id = "sec-form-d"
    discovery_hosts = ("efts.sec.gov",)

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self.settings = settings
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="SEC Form D Private Funding Filings",
            description=(
                "Search SEC EDGAR Regulation D (Form D and D/A) private securities offerings "
                "to track private startup and fund raises before press announcements."
            ),
            homepage="https://efts.sec.gov/",
            license="U.S. Government public-domain SEC EDGAR filings.",
            attribution="U.S. Securities and Exchange Commission (EDGAR EFTS)",
            capabilities=(
                CapabilityDescriptor(
                    id="offerings.search",
                    input_model=FormDSearchInput,
                    summary="Search Reg D private funding filings by issuer name.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"offerings.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "offerings.search" or not isinstance(options, FormDSearchInput):
            raise UpstreamError("Expected offerings.search with an issuer query")
        q = quote_plus(f'"{options.query}"')
        url = f"https://efts.sec.gov/LATEST/search-index?q={q}&forms=D,D/A"
        ua = self.settings.user_agent or _DEFAULT_SEC_UA
        result = await self.http.get(
            url,
            headers={"User-Agent": ua, "Accept": "application/json"},
            allowed_hosts=self.discovery_hosts,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json())
        hits_obj = as_object(payload.get("hits"))
        total_obj = as_object(hits_obj.get("total"))
        total_value = total_obj.get("value")
        total_hits = total_value if isinstance(total_value, int) else 0

        primitives: list[Primitive] = []
        filings_data: list[dict[str, JsonValue]] = []
        for raw_hit in as_list(hits_obj.get("hits"))[: options.limit]:
            hit = as_object(raw_hit)
            src = as_object(hit.get("_source"))
            hit_id = str(hit.get("_id") or "")
            filename = hit_id.split(":", 1)[1] if ":" in hit_id else "primary_doc.xml"
            adsh = str(src.get("adsh") or "")
            ciks = [str(c) for c in as_list(src.get("ciks")) if isinstance(c, str)]
            cik = ciks[0] if ciks else ""
            display_names = [
                str(n) for n in as_list(src.get("display_names")) if isinstance(n, str)
            ]
            entity_name = (
                re.sub(r"\s*\(CIK\s+\d+\)\s*$", "", display_names[0]).strip()
                if display_names
                else options.query
            )
            form = str(src.get("form") or "D")
            file_date = src.get("file_date")
            filed_at: datetime | None = None
            if isinstance(file_date, str):
                try:
                    filed_at = datetime.strptime(file_date, "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError:
                    filed_at = None
            biz_locations = [
                str(loc) for loc in as_list(src.get("biz_locations")) if isinstance(loc, str)
            ]
            inc_states = [str(s) for s in as_list(src.get("inc_states")) if isinstance(s, str)]
            items = [str(i) for i in as_list(src.get("items")) if isinstance(i, str)]
            doc_url = _edgar_doc_url(cik, adsh, filename) if cik and adsh else result.url

            primitives.append(
                Filing(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{adsh or hit_id}",
                    title=f"{entity_name} — Form {form} ({file_date or 'undated'})",
                    entity_name=entity_name,
                    form_type=form,
                    filed_at=filed_at,
                    accession_number=adsh or None,
                    url=doc_url,
                    documents=[
                        Link(url=doc_url, rel="primary_document", media_type="application/xml")
                    ],
                    identifiers={
                        **({"cik": cik} if cik else {}),
                        **({"accession_number": adsh} if adsh else {}),
                    },
                    labels=["statutory", "private_funding", f"form_{form.lower()}"],
                    attributes={
                        "business_locations": biz_locations,
                        "incorporation_states": inc_states,
                        "exemption_items": items,
                        "verification_tier": "statutory",
                    },
                )
            )
            filings_data.append(
                {
                    "entity_name": entity_name,
                    "cik": cik or None,
                    "form": form,
                    "file_date": file_date if isinstance(file_date, str) else None,
                    "accession_number": adsh or None,
                    "business_locations": list(biz_locations),
                    "incorporation_states": list(inc_states),
                    "exemption_items": list(items),
                    "document_url": doc_url,
                }
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "query": options.query,
                "total_hits": total_hits,
                "returned_count": len(filings_data),
                "verification_tier": "statutory",
                "filings": filings_data,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def _analyze_jobs(
    board: str,
    jobs: list[dict[str, str]],
) -> tuple[list[dict[str, JsonValue]], list[dict[str, str]], dict[str, int]]:
    tech_counts: Counter[tuple[str, str]] = Counter()
    tech_examples: dict[str, str] = {}
    reporting_edges: list[dict[str, str]] = []
    seen_edges: set[tuple[str, str]] = set()
    dept_counts: Counter[str] = Counter()

    for job in jobs:
        title = job.get("title", "").strip()
        dept = job.get("department", "").strip() or "Unspecified"
        dept_counts[dept] += 1
        job_url = job.get("url", "")
        text = f"{title}\n{job.get('content', '')}"

        for pattern, tech_name, category in _ATS_TECH_SIGNATURES:
            if re.search(pattern, text, re.I):
                tech_counts[(tech_name, category)] += 1
                tech_examples.setdefault(tech_name, job_url)

        for match in _REPORTING_LINE_RE.finditer(text):
            manager_title = re.sub(r"\s+", " ", match.group(1)).strip(" .,;:-")
            if not title or not manager_title:
                continue
            key = (title.lower(), manager_title.lower())
            if key in seen_edges:
                continue
            seen_edges.add(key)
            start = max(0, match.start() - 30)
            end = min(len(text), match.end() + 40)
            reporting_edges.append(
                {
                    "role": title,
                    "reports_to": manager_title,
                    "edge_type": "stated",
                    "excerpt": re.sub(r"\s+", " ", text[start:end]).strip(),
                    "job_url": job_url,
                }
            )

    technologies: list[dict[str, JsonValue]] = [
        {
            "vendor": tech_name,
            "category": category,
            "mention_count": count,
            "example_job_url": tech_examples.get(tech_name, ""),
        }
        for (tech_name, category), count in tech_counts.most_common()
    ]
    departments = dict(dept_counts.most_common())
    return technologies, reporting_edges, departments


class AtsIntelAdapter(SourceAdapter):
    """Extract backend tech stacks, stated org-chart edges, and hiring velocity from ATS boards."""

    provider_id = "ats-intel"
    discovery_hosts = ("boards-api.greenhouse.io", "api.lever.co", "api.ashbyhq.com")

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="ATS Technographics, Org-Chart & Hiring Signals",
            description=(
                "Analyze a company's public Greenhouse, Lever, or Ashby job board to extract "
                "backend technologies, stated reporting lines, and department hiring counts."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license="Public employer job board postings.",
            attribution="Public employer ATS job board",
            capabilities=(
                CapabilityDescriptor(
                    id="board.analyze",
                    input_model=AtsIntelInput,
                    summary=(
                        "Mine backend tech stack, org-chart edges, and department hiring counts "
                        "from an ATS board."
                    ),
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"board.analyze"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "board.analyze" or not isinstance(options, AtsIntelInput):
            raise UpstreamError("Expected board.analyze with provider and board")
        board = options.board
        if options.provider == "greenhouse":
            url = f"https://boards-api.greenhouse.io/v1/boards/{board}/jobs?content=true"
        elif options.provider == "lever":
            url = f"https://api.lever.co/v0/postings/{board}?mode=json"
        else:
            url = f"https://api.ashbyhq.com/posting-api/job-board/{board}"

        result = await self.http.get(url, allowed_hosts=self.discovery_hosts)
        ensure_success(result, provider=self.provider_id)
        payload = result.json()

        normalized_jobs: list[dict[str, str]] = []
        if options.provider == "greenhouse":
            obj = as_object(payload)
            for raw in as_list(obj.get("jobs"))[: options.max_jobs]:
                row = as_object(raw)
                depts = as_list(row.get("departments"))
                dept_name = (
                    str(as_object(depts[0]).get("name") or "") if depts else ""
                )
                normalized_jobs.append(
                    {
                        "title": str(row.get("title") or ""),
                        "department": dept_name,
                        "url": str(row.get("absolute_url") or result.url),
                        "content": _strip_html(str(row.get("content") or "")),
                    }
                )
        elif options.provider == "lever":
            for raw in as_list(payload)[: options.max_jobs]:
                row = as_object(raw)
                cats = as_object(row.get("categories"))
                desc = str(row.get("descriptionPlain") or row.get("description") or "")
                lists = as_list(row.get("lists"))
                extra = " ".join(
                    _strip_html(str(as_object(item).get("content") or ""))
                    for item in lists
                )
                normalized_jobs.append(
                    {
                        "title": str(row.get("text") or ""),
                        "department": str(cats.get("department") or cats.get("team") or ""),
                        "url": str(row.get("hostedUrl") or result.url),
                        "content": f"{_strip_html(desc)} {extra}".strip(),
                    }
                )
        else:
            obj = as_object(payload)
            for raw in as_list(obj.get("jobs"))[: options.max_jobs]:
                row = as_object(raw)
                normalized_jobs.append(
                    {
                        "title": str(row.get("title") or ""),
                        "department": str(row.get("department") or row.get("team") or ""),
                        "url": str(row.get("jobUrl") or result.url),
                        "content": _strip_html(
                            str(row.get("descriptionPlain") or row.get("descriptionHtml") or "")
                        ),
                    }
                )

        technologies, reporting_edges, departments = _analyze_jobs(board, normalized_jobs)
        now = datetime.now(UTC)

        primitives: list[Primitive] = []
        for idx, tech in enumerate(technologies[:40]):
            vendor = str(tech["vendor"])
            slug = re.sub(r"[^a-z0-9]+", "-", vendor.lower()).strip("-")
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{options.provider}:{board}:tech:{slug}:{idx}",
                    title=f"{board} mentions {vendor} in {tech['mention_count']} job posting(s)",
                    metric="ats_technology",
                    value=vendor,
                    observed_at=now,
                    url=str(tech.get("example_job_url") or result.url),
                    identifiers={"ats_provider": options.provider, "board": board},
                    labels=[str(tech["category"]), "published_exact", "backend_tech"],
                    dimensions={
                        "category": tech["category"],
                        "mention_count": tech["mention_count"],
                        "verification_tier": "published_exact",
                    },
                )
            )

        for idx, edge in enumerate(reporting_edges[:25]):
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{options.provider}:{board}:org:{idx}",
                    title=f"{edge['role']} -> reports to {edge['reports_to']}",
                    metric="org_reporting_line",
                    value=f"{edge['role']} -> {edge['reports_to']}",
                    observed_at=now,
                    url=edge["job_url"] or result.url,
                    identifiers={"ats_provider": options.provider, "board": board},
                    labels=["org_chart", "stated", "published_exact"],
                    dimensions={
                        "role": edge["role"],
                        "reports_to": edge["reports_to"],
                        "edge_type": edge["edge_type"],
                        "excerpt": edge["excerpt"],
                        "verification_tier": "published_exact",
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "ats_provider": options.provider,
                "board": board,
                "jobs_analyzed": len(normalized_jobs),
                "verification_tier": "published_exact",
                "technology_count": len(technologies),
                "technologies": technologies,
                "reporting_edge_count": len(reporting_edges),
                "reporting_edges": reporting_edges,
                "department_hiring_velocity": departments,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [
        SecFormDAdapter(settings, http),
        AtsIntelAdapter(http),
    ]
