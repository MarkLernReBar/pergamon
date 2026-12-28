"""Zero-key technographics and public domain footprint providers.

Covers four live, protocol-level and public-web intelligence adapters:
- ``dns-tech``: Cloudflare DoH TXT/SPF/MX/NS/DMARC technology fingerprinting.
- ``ct-logs``: Certificate Transparency (crt.sh) subdomain and surface discovery.
- ``web-tech``: HTTP header, CSP, script, and meta-tag stack fingerprinting.
- ``trust-center``: Public GDPR Article 28 /subprocessors and trust-center vendor extraction.
"""

from __future__ import annotations

import asyncio
import json
import re
import socket
from datetime import UTC, datetime
from urllib.parse import urljoin, urlsplit

from bs4 import BeautifulSoup
from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import UpstreamError, UpstreamRejected
from pergamon.http import (
    HttpGateway,
    HttpResult,
    ensure_success,
    note_errors,
    note_unread,
    replaceable,
)
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

_DOMAIN_PATTERN = r"^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$"


class DomainInput(BaseModel, extra="forbid", str_strip_whitespace=True, str_to_lower=True):
    domain: str = Field(
        max_length=253,
        pattern=_DOMAIN_PATTERN,
        description="Bare DNS domain name (for example, stripe.com).",
    )


class CtLogsInput(DomainInput):
    limit: int = Field(default=50, ge=1, le=200, description="Maximum unique subdomains to return.")


class TrustCenterInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    domain: str = Field(
        max_length=253,
        pattern=_DOMAIN_PATTERN,
        description="Bare DNS domain name to inspect for public subprocessor lists.",
    )
    url: str | None = Field(
        default=None,
        max_length=512,
        description="Optional explicit HTTPS subprocessor or trust-center URL on the same domain.",
    )


# (pattern, vendor_name, category)
_TXT_VERIFICATION_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("google-site-verification=", "Google Workspace / Search Console", "productivity"),
    ("ms=ms", "Microsoft 365", "productivity"),
    ("atlassian-domain-verification=", "Atlassian", "collaboration"),
    ("stripe-verification=", "Stripe", "payments"),
    ("hubspot-developer-verification=", "HubSpot", "crm_marketing"),
    ("docusign=", "DocuSign", "esignature"),
    ("miro-verification=", "Miro", "collaboration"),
    ("figma-domain-verification=", "Figma", "design"),
    ("slack-domain-verification=", "Slack", "collaboration"),
    ("notion-domain-verification=", "Notion", "collaboration"),
    ("okta-verification=", "Okta", "identity_security"),
    ("apple-domain-verification=", "Apple Business", "productivity"),
    ("facebook-domain-verification=", "Meta Business", "advertising"),
    ("adobe-idp-site-verification=", "Adobe", "productivity"),
    ("zoom_verify_", "Zoom", "collaboration"),
    ("amazonses:", "Amazon SES", "email_infra"),
    ("sendgrid", "SendGrid", "email_infra"),
    ("postmark", "Postmark", "email_infra"),
    ("klaviyo-site-verification=", "Klaviyo", "crm_marketing"),
    ("brevo-code:", "Brevo", "crm_marketing"),
    ("zendeskverification=", "Zendesk", "support"),
    ("datadog-domain-verification=", "Datadog", "observability"),
    ("openai-domain-verification=", "OpenAI", "ai"),
    ("anthropic-domain-verification=", "Anthropic", "ai"),
    ("linear-domain-verification=", "Linear", "engineering"),
    ("vanta-verification=", "Vanta", "compliance"),
    ("drata-verification=", "Drata", "compliance"),
    ("1password-site-verification=", "1Password", "identity_security"),
    ("knowbe4-site-verification=", "KnowBe4", "identity_security"),
    ("cisco-ci-domain-verification=", "Cisco Webex", "collaboration"),
    ("dropbox-domain-verification=", "Dropbox", "productivity"),
    ("canva-site-verification=", "Canva", "design"),
    ("box-domain-verification=", "Box", "productivity"),
    ("mongodb-site-verification=", "MongoDB", "database"),
    ("docker-verification=", "Docker", "engineering"),
    ("postman-domain-verification=", "Postman", "engineering"),
    ("statuspage-domain-verification=", "Atlassian Statuspage", "observability"),
    ("pardot", "Salesforce Pardot", "crm_marketing"),
    ("workday", "Workday", "hr_finance"),
    ("vercel-domain-verify=", "Vercel", "hosting_cdn"),
    ("cloudflare-verify.", "Cloudflare", "hosting_cdn"),
    ("fastly-domain-delegation-", "Fastly", "hosting_cdn"),
    ("ahrefs-site-verification_", "Ahrefs", "seo_analytics"),
    ("have-i-been-pwned-verification=", "Have I Been Pwned", "identity_security"),
    ("loom-site-verification=", "Loom", "collaboration"),
    ("cursor-domain-verification", "Cursor", "engineering"),
    ("sentry-domain-verification=", "Sentry", "observability"),
    ("intercom", "Intercom", "support"),
    ("hubspot", "HubSpot", "crm_marketing"),
)

_SPF_INCLUDE_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("_spf.google.com", "Google Workspace", "email_infra"),
    ("spf.protection.outlook.com", "Microsoft 365", "email_infra"),
    ("_spf.salesforce.com", "Salesforce", "crm_marketing"),
    ("hubspotemail.net", "HubSpot", "crm_marketing"),
    ("mail.zendesk.com", "Zendesk", "support"),
    ("sendgrid.net", "SendGrid", "email_infra"),
    ("mailgun.org", "Mailgun", "email_infra"),
    ("spf.mtasv.net", "Postmark", "email_infra"),
    ("servers.mcsv.net", "Mailchimp", "crm_marketing"),
    ("mktomail.com", "Adobe Marketo", "crm_marketing"),
    ("amazonses.com", "Amazon SES", "email_infra"),
    ("klaviyo.com", "Klaviyo", "crm_marketing"),
    ("spf.brevo.com", "Brevo", "crm_marketing"),
    ("freshdesk.com", "Freshdesk", "support"),
    ("intercom.io", "Intercom", "support"),
    ("shops.shopify.com", "Shopify", "ecommerce"),
    ("_spf.atlassian.net", "Atlassian", "collaboration"),
    ("mimecast.com", "Mimecast", "identity_security"),
    ("pphosted.com", "Proofpoint", "identity_security"),
    ("spf.mandrillapp.com", "Mailchimp Mandrill", "email_infra"),
    ("mail.helpscout.net", "Help Scout", "support"),
    ("sparkpostmail.com", "SparkPost", "email_infra"),
)

_MX_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("google.com", "Google Workspace", "email_infra"),
    ("googlemail.com", "Google Workspace", "email_infra"),
    ("protection.outlook.com", "Microsoft 365", "email_infra"),
    ("pphosted.com", "Proofpoint", "identity_security"),
    ("mimecast.com", "Mimecast", "identity_security"),
    ("messagelabs.com", "Broadcom Email Security", "identity_security"),
    ("barracudanetworks.com", "Barracuda", "identity_security"),
    ("zoho.com", "Zoho Mail", "email_infra"),
    ("fastmail.com", "Fastmail", "email_infra"),
    ("protonmail.ch", "Proton Mail", "email_infra"),
    ("yahoodns.net", "Yahoo Mail", "email_infra"),
    ("secureserver.net", "GoDaddy Email", "email_infra"),
)

_NS_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("cloudflare.com", "Cloudflare DNS", "hosting_cdn"),
    ("awsdns-", "AWS Route 53", "cloud_infra"),
    ("googledomains.com", "Google Cloud DNS", "cloud_infra"),
    ("ns-cloud-", "Google Cloud DNS", "cloud_infra"),
    ("azure-dns.", "Microsoft Azure DNS", "cloud_infra"),
    ("nsone.net", "IBM NS1", "hosting_cdn"),
    ("ultradns.", "Vercara UltraDNS", "hosting_cdn"),
    ("akam.net", "Akamai Edge DNS", "hosting_cdn"),
    ("dynect.net", "Oracle Dyn", "hosting_cdn"),
    ("domaincontrol.com", "GoDaddy DNS", "hosting_cdn"),
    ("registrar-servers.com", "Namecheap DNS", "hosting_cdn"),
    ("digitalocean.com", "DigitalOcean DNS", "cloud_infra"),
    ("vercel-dns.com", "Vercel DNS", "hosting_cdn"),
    ("dnsimple.com", "DNSimple", "hosting_cdn"),
)

_SUBDOMAIN_SURFACE_HINTS: tuple[tuple[str, str], ...] = (
    ("okta", "identity_sso"),
    ("sso", "identity_sso"),
    ("auth", "identity_sso"),
    ("vpn", "remote_access"),
    ("jira", "engineering_tools"),
    ("confluence", "collaboration"),
    ("gitlab", "engineering_tools"),
    ("jenkins", "engineering_tools"),
    ("argocd", "engineering_tools"),
    ("grafana", "observability"),
    ("kibana", "observability"),
    ("sentry", "observability"),
    ("status", "status_page"),
    ("trust", "trust_center"),
    ("security", "security_portal"),
    ("docs", "documentation"),
    ("developer", "developer_portal"),
    ("api", "api_surface"),
    ("staging", "staging_env"),
    ("sandbox", "sandbox_env"),
    ("careers", "hiring"),
    ("jobs", "hiring"),
    ("shop", "ecommerce"),
    ("store", "ecommerce"),
    ("support", "support_portal"),
    ("help", "support_portal"),
    ("community", "community"),
    ("blog", "content"),
    ("billing", "billing"),
    ("snowflake", "data_warehouse"),
    ("looker", "bi_analytics"),
    ("metabase", "bi_analytics"),
)

_WEB_HEADER_SIGNATURES: tuple[tuple[str, str, str, str], ...] = (
    ("cf-ray", "", "Cloudflare", "hosting_cdn"),
    ("x-vercel-id", "", "Vercel", "hosting_cdn"),
    ("x-nf-request-id", "", "Netlify", "hosting_cdn"),
    ("x-amz-cf-id", "", "AWS CloudFront", "hosting_cdn"),
    ("x-shopify-stage", "", "Shopify", "ecommerce"),
    ("x-wix-request-id", "", "Wix", "cms"),
    ("x-github-request-id", "", "GitHub Pages", "hosting_cdn"),
    ("x-drupal-cache", "", "Drupal", "cms"),
    ("server", "cloudflare", "Cloudflare", "hosting_cdn"),
    ("server", "vercel", "Vercel", "hosting_cdn"),
    ("server", "netlify", "Netlify", "hosting_cdn"),
    ("server", "fastly", "Fastly", "hosting_cdn"),
    ("server", "akamai", "Akamai", "hosting_cdn"),
    ("server", "amazons3", "AWS S3", "cloud_infra"),
    ("server", "gws", "Google Web Server", "cloud_infra"),
    ("server", "nginx", "NGINX", "web_server"),
    ("server", "envoy", "Envoy Proxy", "web_server"),
    ("x-powered-by", "next.js", "Next.js", "frontend"),
    ("x-powered-by", "express", "Express.js", "backend"),
    ("x-powered-by", "php", "PHP", "backend"),
    ("x-powered-by", "wp engine", "WP Engine", "cms"),
    ("via", "varnish", "Varnish / Fastly", "hosting_cdn"),
    ("via", "cloudfront", "AWS CloudFront", "hosting_cdn"),
)

_WEB_HTML_SIGNATURES: tuple[tuple[str, str, str], ...] = (
    ("__next_data__", "Next.js", "frontend"),
    ("/_next/static/", "Next.js", "frontend"),
    ("__nuxt__", "Nuxt.js", "frontend"),
    ("cdn.shopify.com", "Shopify", "ecommerce"),
    ("wp-content/", "WordPress", "cms"),
    ("webflow.com", "Webflow", "cms"),
    ("framerusercontent.com", "Framer", "cms"),
    ("js.hs-scripts.com", "HubSpot", "crm_marketing"),
    ("js.hsforms.net", "HubSpot", "crm_marketing"),
    ("munchkin.marketo.net", "Adobe Marketo", "crm_marketing"),
    ("cdn.segment.com", "Segment", "analytics"),
    ("googletagmanager.com", "Google Tag Manager", "analytics"),
    ("google-analytics.com", "Google Analytics", "analytics"),
    ("us.i.posthog.com", "PostHog", "analytics"),
    ("cdn.mxpnl.com", "Mixpanel", "analytics"),
    ("cdn.amplitude.com", "Amplitude", "analytics"),
    ("browser-intake-datadoghq.com", "Datadog RUM", "observability"),
    ("browser.sentry-cdn.com", "Sentry", "observability"),
    ("widget.intercom.io", "Intercom", "support"),
    ("js.driftt.com", "Drift", "support"),
    ("static.zdassets.com", "Zendesk", "support"),
    ("client.crisp.chat", "Crisp", "support"),
    ("js.stripe.com", "Stripe", "payments"),
    ("js.chargebee.com", "Chargebee", "payments"),
    ("cdn.paddle.com", "Paddle", "payments"),
    ("cdn.cookielaw.org", "OneTrust", "compliance"),
    ("boards.greenhouse.io", "Greenhouse", "ats"),
    ("jobs.lever.co", "Lever", "ats"),
    ("jobs.ashbyhq.com", "Ashby", "ats"),
    ("clerk.accounts.dev", "Clerk", "identity_security"),
    ("auth0.com", "Auth0", "identity_security"),
    ("okta.com", "Okta", "identity_security"),
    ("workos.com", "WorkOS", "identity_security"),
    ("app.vanta.com", "Vanta Trust Center", "compliance"),
    ("trust.drata.com", "Drata Trust Center", "compliance"),
    ("safebase.io", "SafeBase Trust Center", "compliance"),
    ("6sc.co", "6sense", "crm_marketing"),
    ("clearbit.com", "Clearbit", "crm_marketing"),
    ("ws.zoominfo.com", "ZoomInfo WebSights", "crm_marketing"),
    ("gong.io", "Gong", "sales_tech"),
    ("calendly.com", "Calendly", "sales_tech"),
    ("chilipiper.com", "Chili Piper", "sales_tech"),
)

_SUBPROCESSOR_VENDORS: tuple[tuple[str, str, str], ...] = (
    (r"\b(?:amazon web services|aws)\b", "Amazon Web Services", "cloud_infra"),
    (r"\b(?:google cloud|gcp|google llc)\b", "Google Cloud Platform", "cloud_infra"),
    (r"\b(?:microsoft azure|azure)\b", "Microsoft Azure", "cloud_infra"),
    (r"\bcloudflare\b", "Cloudflare", "hosting_cdn"),
    (r"\bfastly\b", "Fastly", "hosting_cdn"),
    (r"\bvercel\b", "Vercel", "hosting_cdn"),
    (r"\bsnowflake\b", "Snowflake", "data_warehouse"),
    (r"\bdatabricks\b", "Databricks", "data_warehouse"),
    (r"\bbigquery\b", "Google BigQuery", "data_warehouse"),
    (r"\bdatadog\b", "Datadog", "observability"),
    (r"\bsentry\b", "Sentry", "observability"),
    (r"\bnew relic\b", "New Relic", "observability"),
    (r"\bpagerduty\b", "PagerDuty", "observability"),
    (r"\bstripe\b", "Stripe", "payments"),
    (r"\badyen\b", "Adyen", "payments"),
    (r"\bokta\b", "Okta", "identity_security"),
    (r"\bauth0\b", "Auth0", "identity_security"),
    (r"\bworkos\b", "WorkOS", "identity_security"),
    (r"\bhubspot\b", "HubSpot", "crm_marketing"),
    (r"\bsalesforce\b", "Salesforce", "crm_marketing"),
    (r"\bzendesk\b", "Zendesk", "support"),
    (r"\bintercom\b", "Intercom", "support"),
    (r"\bslack\b", "Slack", "collaboration"),
    (r"\bopenai\b", "OpenAI", "ai"),
    (r"\banthropic\b", "Anthropic", "ai"),
    (r"\bcohere\b", "Cohere", "ai"),
    (r"\btwilio\b", "Twilio", "communications"),
    (r"\bsendgrid\b", "SendGrid", "email_infra"),
    (r"\bpostmark\b", "Postmark", "email_infra"),
    (r"\bmailgun\b", "Mailgun", "email_infra"),
    (r"\bmongodb\b", "MongoDB", "database"),
    (r"\bsupabase\b", "Supabase", "database"),
    (r"\bconfluent\b", "Confluent", "data_infra"),
    (r"\bsegment\b", "Segment", "analytics"),
    (r"\bmixpanel\b", "Mixpanel", "analytics"),
    (r"\bposthog\b", "PostHog", "analytics"),
    (r"\bamplitude\b", "Amplitude", "analytics"),
    (r"\blaunchdarkly\b", "LaunchDarkly", "engineering"),
    (r"\balgolia\b", "Algolia", "search"),
    (r"\blinear\b", "Linear", "engineering"),
    (r"\batlassian\b", "Atlassian", "collaboration"),
    (r"\bnotion\b", "Notion", "collaboration"),
    (r"\bfigma\b", "Figma", "design"),
    (r"\bdocusign\b", "DocuSign", "esignature"),
    (r"\bvanta\b", "Vanta", "compliance"),
    (r"\bdrata\b", "Drata", "compliance"),
    (r"\bgong\b", "Gong", "sales_tech"),
    (r"\bfivetran\b", "Fivetran", "data_infra"),
    (r"\bdbt labs\b", "dbt Labs", "data_infra"),
    (r"\bgithub\b", "GitHub", "engineering"),
)


def _clean_dns_text(raw: str) -> str:
    text = raw.strip()
    if text.startswith('"') and text.endswith('"'):
        text = text[1:-1]
    return text.replace('" "', "")


_BLOCK_PAGE = re.compile(
    r"just a moment|attention required|access (?:is |to this page has been )?denied|"
    r"checking your browser|are you (?:a robot|human)|you are (?:not a robot|human)|captcha|"
    r"pardon our interruption|request (?:blocked|rejected)|you have been blocked|unusual traffic",
    re.I,
)
_NOT_FOUND = re.compile(
    r"\b404\b|\bnot found\b|\b(?:does not|doesn['\u2019]t|no longer) exists?\b|"
    r"\b(?:can(?:not|['\u2019]t)|could(?: not|n['\u2019]t)) "
    r"(?:be found|find (?:the|that|this) page)\b",
    re.I,
)
_SUBPROCESSOR_WORDS = re.compile(
    r"\bsub[- ]?processors?\b|\bservice providers?\b|\bthird[- ]part(?:y|ies)\b", re.I
)


def _visible_text(html: str) -> tuple[str, str]:
    """The page title and the text a reader sees without running scripts."""
    soup = BeautifulSoup(html, "html.parser")
    title = soup.title.get_text(" ", strip=True) if soup.title else ""
    for tag in soup(["script", "style", "noscript", "template", "title"]):
        tag.decompose()
    return title, soup.get_text(" ", strip=True)


def _is_block_page(title: str, text: str) -> bool:
    """A block page says so in its title, or is a few words with no title."""
    return _BLOCK_PAGE.search(title or text[:200]) is not None and len(text) < 2000


def _parse_spf_includes(txt_records: list[str]) -> list[str]:
    includes: list[str] = []
    for record in txt_records:
        if not record.lower().startswith("v=spf1"):
            continue
        for match in re.finditer(r"include:([a-zA-Z0-9._-]+)", record, re.I):
            includes.append(match.group(1).lower())
    return includes


def _extract_dmarc_policy(dmarc_records: list[str]) -> str | None:
    for record in dmarc_records:
        match = re.search(r"\bp=([a-zA-Z]+)", record, re.I)
        if match:
            return match.group(1).lower()
    return None


class DnsTechAdapter(SourceAdapter):
    """Fingerprint SaaS, cloud, and email infrastructure from live public DNS records via DoH."""

    provider_id = "dns-tech"
    discovery_hosts = ("cloudflare-dns.com",)

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="DNS Technographics (DoH)",
            description=(
                "Inspect public TXT, SPF, MX, NS, and DMARC records via DNS-over-HTTPS "
                "to identify verified SaaS, email, cloud, and security vendors."
            ),
            homepage="https://developers.cloudflare.com/1.1.1.1/encryption/dns-over-https/",
            license="Public DNS protocol data via Cloudflare 1.1.1.1 DoH.",
            attribution="Public DNS records queried via Cloudflare DoH",
            capabilities=(
                CapabilityDescriptor(
                    id="records.inspect",
                    input_model=DomainInput,
                    summary="Inspect domain TXT/SPF/MX/NS/DMARC records for technology signals.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"records.inspect"}

    async def _query_doh(self, name: str, record_type: str) -> tuple[list[str] | None, str]:
        """Return the records, or None when the name servers gave no usable answer."""
        url = f"https://cloudflare-dns.com/dns-query?name={name}&type={record_type}"
        result = await self.http.get(
            url,
            headers={"Accept": "application/dns-json"},
            allowed_hosts=self.discovery_hosts,
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json())
        answer = as_list(payload.get("Answer") or [])
        # DNS leaves Answer out for a missing record. Only status 0 and 3 mean that.
        if not answer and payload.get("Status") not in (0, 3):
            return None, result.url
        values: list[str] = []
        for entry in answer:
            row = as_object(entry)
            data = row.get("data")
            if isinstance(data, str) and data.strip():
                values.append(_clean_dns_text(data))
        return values if values or not answer else None, result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "records.inspect" or not isinstance(options, DomainInput):
            raise UpstreamError("Expected records.inspect with a bare domain")
        domain = options.domain
        asked = {
            "TXT": (domain, "TXT"),
            "MX": (domain, "MX"),
            "NS": (domain, "NS"),
            "DMARC": (f"_dmarc.{domain}", "TXT"),
        }
        replies = await asyncio.gather(
            *(self._query_doh(*question) for question in asked.values()), return_exceptions=True
        )
        answers: dict[str, tuple[list[str] | None, str]] = {}
        for name, reply in zip(asked, replies, strict=True):
            if not isinstance(reply, BaseException):
                answers[name] = reply
            elif not isinstance(reply, UpstreamError) or all(
                isinstance(each, BaseException) for each in replies
            ):
                raise reply
            else:  # One kind of record that fails does not hide the others.
                answers[name] = None, "https://cloudflare-dns.com/dns-query"
        txt_res, mx_res, ns_res, dmarc_res = answers.values()
        unread = [name for name, (records, _) in answers.items() if records is None]
        if unread:
            note_unread(errors=[each for each in replies if isinstance(each, UpstreamError)])
        txt_records, txt_url = txt_res[0] or [], txt_res[1]
        mx_records, mx_url = mx_res[0] or [], mx_res[1]
        ns_records, ns_url = ns_res[0] or [], ns_res[1]
        dmarc_records, dmarc_url = dmarc_res[0] or [], dmarc_res[1]

        now = datetime.now(UTC)
        detected: dict[tuple[str, str], dict[str, str]] = {}

        for record in txt_records:
            low = record.lower()
            for needle, vendor, category in _TXT_VERIFICATION_SIGNATURES:
                if needle in low:
                    detected.setdefault(
                        (vendor, "txt_verification"),
                        {
                            "vendor": vendor,
                            "category": category,
                            "signal_type": "txt_verification",
                            "evidence": record[:180],
                            "source_url": txt_url,
                        },
                    )

        spf_includes = _parse_spf_includes(txt_records)
        for inc in spf_includes:
            for needle, vendor, category in _SPF_INCLUDE_SIGNATURES:
                if needle in inc:
                    detected.setdefault(
                        (vendor, "spf_include"),
                        {
                            "vendor": vendor,
                            "category": category,
                            "signal_type": "spf_include",
                            "evidence": f"include:{inc}",
                            "source_url": txt_url,
                        },
                    )

        mx_hosts = [rec.split()[-1].rstrip(".").lower() for rec in mx_records if rec.split()]
        for host in mx_hosts:
            for needle, vendor, category in _MX_SIGNATURES:
                if needle in host:
                    detected.setdefault(
                        (vendor, "mx"),
                        {
                            "vendor": vendor,
                            "category": category,
                            "signal_type": "mx",
                            "evidence": host,
                            "source_url": mx_url,
                        },
                    )

        ns_hosts = [rec.rstrip(".").lower() for rec in ns_records]
        for host in ns_hosts:
            for needle, vendor, category in _NS_SIGNATURES:
                if needle in host:
                    detected.setdefault(
                        (vendor, "ns"),
                        {
                            "vendor": vendor,
                            "category": category,
                            "signal_type": "ns",
                            "evidence": host,
                            "source_url": ns_url,
                        },
                    )

        missing = f"The {', '.join(unread)} records of {domain} could not be read"
        # DMARC names a mail policy, not a tool.
        if set(unread) - {"DMARC"} and not detected:
            raise UpstreamError(f"{missing}. This is not evidence that it uses no known tools")

        primitives: list[Primitive] = []
        sorted_detected = sorted(detected.values(), key=lambda x: (x["category"], x["vendor"]))
        for idx, item in enumerate(sorted_detected):
            slug = re.sub(r"[^a-z0-9]+", "-", item["vendor"].lower()).strip("-")
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{domain}:{slug}:{item['signal_type']}:{idx}",
                    title=f"{domain} uses {item['vendor']} ({item['signal_type']})",
                    metric="dns_technology",
                    value=item["vendor"],
                    observed_at=now,
                    url=item["source_url"],
                    identifiers={"domain": domain},
                    labels=[item["category"], item["signal_type"], "protocol_verified"],
                    dimensions={
                        "category": item["category"],
                        "signal_type": item["signal_type"],
                        "verification_tier": "protocol_verified",
                        "raw_evidence": item["evidence"],
                    },
                )
            )

        dmarc_policy = _extract_dmarc_policy(dmarc_records)
        return AdapterResult(
            primitives=primitives,
            data={
                "domain": domain,
                "verification_tier": "protocol_verified",
                "technology_count": len(primitives),
                "technologies": [
                    {
                        "vendor": item["vendor"],
                        "category": item["category"],
                        "signal_type": item["signal_type"],
                        "evidence": item["evidence"],
                    }
                    for item in sorted_detected
                ],
                "spf_includes": spf_includes,
                "mx_hosts": mx_hosts,
                "ns_hosts": ns_hosts,
                "dmarc_policy": dmarc_policy,
                "txt_record_count": len(txt_records),
                **({"note": f"{missing}, so this answer is incomplete."} if unread else {}),
            },
            source_urls=[txt_url, mx_url, ns_url, dmarc_url],
            upstream_status=200,
        )


class CtLogsAdapter(SourceAdapter):
    """Discover subdomains and internal surfaces from Certificate Transparency logs."""

    provider_id = "ct-logs"
    discovery_hosts = ("crt.sh",)

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Certificate Transparency Logs (crt.sh)",
            description=(
                "Query public SSL/TLS Certificate Transparency logs to enumerate subdomains, "
                "internal tool surfaces, and staging environments."
            ),
            homepage="https://crt.sh",
            license="Public Certificate Transparency log data via Sectigo crt.sh.",
            attribution="crt.sh / Certificate Transparency Logs",
            capabilities=(
                CapabilityDescriptor(
                    id="subdomains.search",
                    input_model=CtLogsInput,
                    summary="Enumerate issued subdomains and operational surfaces for a domain.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"subdomains.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "subdomains.search" or not isinstance(options, CtLogsInput):
            raise UpstreamError("Expected subdomains.search with a bare domain")
        domain = options.domain
        url = f"https://crt.sh/?q=%25.{domain}&output=json"
        result = await self.http.get(url, allowed_hosts=self.discovery_hosts)
        ensure_success(result, provider=self.provider_id)
        rows = as_list(result.json())

        skipped = 0
        subdomains: dict[str, dict[str, str | None]] = {}
        for raw in rows:
            entry = as_object(raw)
            name_value = entry.get("name_value")
            if not isinstance(name_value, str):
                skipped += 1
                continue
            not_before = entry.get("not_before")
            not_before_str = not_before if isinstance(not_before, str) else None
            issuer = entry.get("issuer_name")
            issuer_str = issuer if isinstance(issuer, str) else None
            for candidate in name_value.splitlines():
                host = candidate.strip().lower().removeprefix("*.")
                if not host or (host != domain and not host.endswith("." + domain)):
                    continue
                existing = subdomains.get(host)
                if existing is None:
                    subdomains[host] = {
                        "host": host,
                        "first_seen": not_before_str,
                        "latest_seen": not_before_str,
                        "issuer": issuer_str,
                    }
                elif not_before_str:
                    if existing["first_seen"] is None or not_before_str < existing["first_seen"]:
                        existing["first_seen"] = not_before_str
                    if existing["latest_seen"] is None or not_before_str > existing["latest_seen"]:
                        existing["latest_seen"] = not_before_str

        if skipped and skipped == len(rows):
            raise UpstreamError(
                "crt.sh listed certificates without host names, so none could be read. "
                "This is not evidence that the domain has no subdomains"
            )
        now = datetime.now(UTC)
        sorted_hosts = sorted(subdomains.values(), key=lambda item: str(item["host"]))
        surfaces: dict[str, list[str]] = {}
        for item in sorted_hosts:
            host = str(item["host"])
            prefix = host.removesuffix("." + domain)
            for token, surface in _SUBDOMAIN_SURFACE_HINTS:
                if token in prefix.split(".") or prefix.startswith(token):
                    surfaces.setdefault(surface, []).append(host)

        primitives: list[Primitive] = []
        for item in sorted_hosts[: options.limit]:
            host = str(item["host"])
            matched_surfaces = [
                surface
                for surface, hosts in surfaces.items()
                if host in hosts
            ]
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{host}",
                    title=host,
                    metric="ct_subdomain",
                    value=host,
                    observed_at=now,
                    url=result.url,
                    identifiers={"domain": domain, "hostname": host},
                    labels=["protocol_verified", *matched_surfaces],
                    dimensions={
                        "verification_tier": "protocol_verified",
                        "first_seen": item["first_seen"],
                        "latest_seen": item["latest_seen"],
                        "surfaces": list(matched_surfaces),
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "domain": domain,
                "verification_tier": "protocol_verified",
                "total_unique_subdomains": len(sorted_hosts),
                "returned_count": len(primitives),
                "inferred_surfaces": {k: sorted(set(v))[:10] for k, v in sorted(surfaces.items())},
                "subdomains": [
                    {
                        "host": item["host"],
                        "first_seen": item["first_seen"],
                        "latest_seen": item["latest_seen"],
                    }
                    for item in sorted_hosts[: options.limit]
                ],
                **(
                    {"note": f"{skipped} certificates had no host name and are left out."}
                    if skipped
                    else {}
                ),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def _fingerprint_http_response(
    domain: str, result: HttpResult
) -> tuple[list[dict[str, str]], dict[str, str]]:
    found: dict[tuple[str, str], dict[str, str]] = {}
    headers_lower = {k.lower(): v for k, v in result.headers.items()}
    for header_name, needle, vendor, category in _WEB_HEADER_SIGNATURES:
        val = headers_lower.get(header_name)
        if val is None:
            continue
        if not needle or needle in val.lower():
            found.setdefault(
                (vendor, "http_header"),
                {
                    "vendor": vendor,
                    "category": category,
                    "signal_type": "http_header",
                    "evidence": f"{header_name}: {val[:120]}",
                },
            )

    html = result.text
    html_lower = html.lower()
    for needle, vendor, category in _WEB_HTML_SIGNATURES:
        if needle in html_lower:
            found.setdefault(
                (vendor, "html_asset"),
                {
                    "vendor": vendor,
                    "category": category,
                    "signal_type": "html_asset",
                    "evidence": needle,
                },
            )

    discovered_links: dict[str, str] = {}
    soup = BeautifulSoup(html, "html.parser")
    generator = soup.find("meta", attrs={"name": re.compile(r"^generator$", re.I)})
    if generator and generator.get("content"):
        content = str(generator.get("content")).strip()
        if content:
            found.setdefault(
                (content[:60], "meta_generator"),
                {
                    "vendor": content[:60],
                    "category": "cms",
                    "signal_type": "meta_generator",
                    "evidence": f"meta[name=generator]={content[:100]}",
                },
            )

    for anchor in soup.find_all("a", href=True):
        href = str(anchor["href"]).strip()
        if not href or href.startswith(("#", "mailto:", "tel:", "javascript:")):
            continue
        full = urljoin(result.url, href)
        low_href = full.lower()
        if "subprocessor" in low_href and "subprocessors" not in discovered_links:
            discovered_links["subprocessors"] = full
        elif (
            ("/trust" in low_href or f"trust.{domain}" in low_href)
            and "trust" not in discovered_links
        ):
            discovered_links["trust"] = full
        elif ("/careers" in low_href or "/jobs" in low_href) and "careers" not in discovered_links:
            discovered_links["careers"] = full
        elif "/security" in low_href and "security" not in discovered_links:
            discovered_links["security"] = full

    return sorted(found.values(), key=lambda x: (x["category"], x["vendor"])), discovered_links


def _is_json(body: str) -> bool:
    body = body.lstrip("\ufeff \t\r\n")
    if not body.startswith(("{", "[")):
        return False
    try:
        json.loads(body)
    except ValueError:
        return False
    return True


class WebTechAdapter(SourceAdapter):
    """Detect frontend, CDN, analytics, CRM, payment, and CMS tech from live HTTP responses."""

    provider_id = "web-tech"

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Web Stack Fingerprinting",
            description=(
                "Probe a public company homepage over HTTPS to detect CDN, frontend, CMS, "
                "analytics, CRM, support, and payment technologies from headers and HTML."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license="Public HTTP response metadata from target website.",
            attribution="Target website public HTTP response",
            capabilities=(
                CapabilityDescriptor(
                    id="stack.detect",
                    input_model=DomainInput,
                    summary="Detect technologies and trust/careers links from a domain homepage.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"stack.detect"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "stack.detect" or not isinstance(options, DomainInput):
            raise UpstreamError("Expected stack.detect with a bare domain")
        domain = options.domain
        url = f"https://{domain}/"
        result = await self.http.get(
            url,
            allowed_hosts=(domain, f"*.{domain}"),
        )
        ensure_success(result, provider=self.provider_id)
        title, text = _visible_text(result.text)
        if _is_block_page(title, text):
            raise UpstreamRejected(
                f"{domain} returned a block page instead of its homepage. "
                "This is not evidence that it uses no known tools"
            )
        technologies, discovered_links = _fingerprint_http_response(domain, result)
        # A notice in JSON is no page, so it cannot show that a tool is absent.
        text = "" if _is_json(result.text) else text
        if not text and not technologies:
            raise UpstreamError(
                f"The homepage of {domain} has no readable content. "
                "This is not evidence that it uses no known tools"
            )

        now = datetime.now(UTC)
        primitives: list[Primitive] = []
        for idx, item in enumerate(technologies):
            slug = re.sub(r"[^a-z0-9]+", "-", item["vendor"].lower()).strip("-")
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{domain}:{slug}:{item['signal_type']}:{idx}",
                    title=f"{domain} runs {item['vendor']} ({item['signal_type']})",
                    metric="web_technology",
                    value=item["vendor"],
                    observed_at=now,
                    url=result.url,
                    identifiers={"domain": domain},
                    labels=[item["category"], item["signal_type"], "published_exact"],
                    dimensions={
                        "category": item["category"],
                        "signal_type": item["signal_type"],
                        "verification_tier": "published_exact",
                        "raw_evidence": item["evidence"],
                    },
                )
            )

        return AdapterResult(
            primitives=primitives,
            data={
                "domain": domain,
                "final_url": result.url,
                "verification_tier": "published_exact",
                "technology_count": len(technologies),
                "technologies": technologies,
                "discovered_links": discovered_links,
                **(
                    {}
                    if text
                    else {"note": "The page has no readable text, so tools may be missing."}
                ),
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def _extract_subprocessors_from_html(html: str) -> list[dict[str, str]]:
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style", "noscript"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)
    matched: dict[str, dict[str, str]] = {}
    for pattern, vendor, category in _SUBPROCESSOR_VENDORS:
        m = re.search(pattern, text, re.I)
        if m:
            start = max(0, m.start() - 40)
            end = min(len(text), m.end() + 80)
            snippet = text[start:end].strip()
            matched[vendor] = {
                "vendor": vendor,
                "category": category,
                "excerpt": snippet,
            }
    return sorted(matched.values(), key=lambda x: (x["category"], x["vendor"]))


class TrustCenterAdapter(SourceAdapter):
    """Extract declared backend vendor stacks from public GDPR /subprocessors and trust centers."""

    provider_id = "trust-center"

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="GDPR Subprocessor & Trust Center Parser",
            description=(
                "Read public GDPR Article 28 /subprocessors pages and trust centers to extract "
                "declared backend cloud, data, AI, and SaaS vendors."
            ),
            homepage="https://github.com/MarkLernReBar/pergamon",
            license="Publicly published GDPR compliance disclosures.",
            attribution="Target company public subprocessor disclosure",
            capabilities=(
                CapabilityDescriptor(
                    id="subprocessors.inspect",
                    input_model=TrustCenterInput,
                    summary="Extract declared backend subprocessors from a public disclosure.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"subprocessors.inspect"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "subprocessors.inspect" or not isinstance(options, TrustCenterInput):
            raise UpstreamError("Expected subprocessors.inspect with a bare domain")
        domain = options.domain
        allowed = (
            domain,
            f"*.{domain}",
            "*.vanta.com",
            "*.drata.com",
            "*.safebase.io",
            "*.whistic.com",
        )
        candidates: list[str]
        if options.url:
            parsed = urlsplit(options.url)
            if parsed.scheme != "https" or not parsed.hostname:
                raise UpstreamError("Trust center url must be a valid HTTPS URL")
            candidates = [options.url]
        else:
            candidates = [
                f"https://{domain}/subprocessors",
                f"https://{domain}/legal/subprocessors",
                f"https://{domain}/legal/service-providers",
                f"https://trust.{domain}/",
            ]

        fetched: HttpResult | None = None
        vendors: list[dict[str, str]] = []
        unread: list[str] = []
        errors: list[Exception] = []
        attempted_urls: list[str] = []
        for candidate in candidates:
            attempted_urls.append(candidate)
            try:
                # Any of these addresses can hold the list. If none does, an unread one is an error.
                with replaceable():
                    res = await self.http.get(candidate, allowed_hosts=allowed)
                    if res.status_code not in (404, 410):
                        ensure_success(res, provider=self.provider_id)
            except Exception as exc:
                # Most companies have no trust subdomain, so a name that does not exist is a no.
                no_host = isinstance(exc.__cause__, socket.gaierror)
                if not (no_host and candidate == f"https://trust.{domain}/"):
                    unread.append(candidate)
                    errors.append(exc)
                continue
            if res.status_code in (404, 410):
                continue
            final = urlsplit(res.url)
            if candidate != options.url and res.url != candidate and (
                final.hostname in (domain, f"www.{domain}") and final.path in ("", "/")
            ):
                continue  # The site sends an unknown address to its homepage.
            title, text = _visible_text(res.text)
            if not text or _is_block_page(title, text):
                unread.append(candidate)
                continue
            vendors = _extract_subprocessors_from_html(res.text)
            if vendors or _SUBPROCESSOR_WORDS.search(text):
                fetched = res
                break
            if not _NOT_FOUND.search(f"{title} {text[:300]}"):
                unread.append(candidate)

        if fetched is None and unread:
            note_errors(errors)
            raise UpstreamError(
                f"No subprocessor list could be read at {', '.join(unread)}. "
                "This is not evidence that the company publishes none"
            )
        now = datetime.now(UTC)
        if fetched is None:
            return AdapterResult(
                primitives=[],
                data={
                    "domain": domain,
                    "found_page": False,
                    "attempted_urls": attempted_urls,
                    "subprocessor_count": 0,
                    "subprocessors": [],
                },
                source_urls=[],
                upstream_status=404,
            )

        primitives: list[Primitive] = []
        for idx, item in enumerate(vendors):
            slug = re.sub(r"[^a-z0-9]+", "-", item["vendor"].lower()).strip("-")
            primitives.append(
                Observation(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:{domain}:{slug}:{idx}",
                    title=f"{domain} declares subprocessor {item['vendor']}",
                    metric="declared_subprocessor",
                    value=item["vendor"],
                    observed_at=now,
                    url=fetched.url,
                    identifiers={"domain": domain},
                    labels=[item["category"], "statutory", "subprocessor"],
                    dimensions={
                        "category": item["category"],
                        "verification_tier": "statutory",
                        "excerpt": item["excerpt"],
                    },
                )
            )

        subprocessor_rows: list[JsonValue] = [dict(v) for v in vendors]
        data: dict[str, JsonValue] = {
            "domain": domain,
            "found_page": True,
            "page_url": fetched.url,
            "verification_tier": "statutory",
            "subprocessor_count": len(vendors),
            "subprocessors": subprocessor_rows,
        }
        if not vendors:
            data["note"] = (
                "The page was read, but it names no vendor this check knows. It may name others."
            )
        return AdapterResult(
            primitives=primitives,
            data=data,
            source_urls=[fetched.url],
            upstream_status=fetched.status_code,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        DnsTechAdapter(http),
        CtLogsAdapter(http),
        WebTechAdapter(http),
        TrustCenterAdapter(http),
    ]
