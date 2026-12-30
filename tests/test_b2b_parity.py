"""Tests for zero-key B2B account intelligence providers and `pergamon probe`."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.errors import UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.local import Local
from pergamon.probe import plan_batch_csv, plan_probe, run_batch_probe, run_probe
from pergamon.providers.b2b_intelligence import AtsIntelAdapter, SecFormDAdapter
from pergamon.providers.ip_company import IpCompanyAdapter, IpLookupInput, classify_network
from pergamon.providers.technographics import (
    CtLogsAdapter,
    DnsTechAdapter,
    TrustCenterAdapter,
    WebTechAdapter,
)
from pergamon.providers.vertical_sizing import PageExtractAdapter
from pergamon.registry import ProviderRegistry


def _build_gateway(handler: httpx.MockTransport) -> tuple[Gateway, HttpGateway]:
    settings = Settings(contact_email="data@example.org")
    http = HttpGateway(settings, transport=handler, resolve_dns=False)
    adapters = [
        DnsTechAdapter(http),
        CtLogsAdapter(http),
        WebTechAdapter(http),
        PageExtractAdapter(http),
        TrustCenterAdapter(http),
        IpCompanyAdapter(http),
        SecFormDAdapter(settings, http),
        AtsIntelAdapter(http),
    ]
    registry = ProviderRegistry(adapters)
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    return gateway, http


def _mock_transport(request: httpx.Request) -> httpx.Response:
    url = str(request.url)
    if "cloudflare-dns.com/dns-query" in url:
        qtype = request.url.params.get("type")
        if qtype == "TXT" and "_dmarc." in (request.url.params.get("name") or ""):
            return httpx.Response(
                200,
                json={"Answer": [{"data": '"v=DMARC1; p=reject; rua=mailto:dmarc@acme.com"'}]},
            )
        if qtype == "TXT":
            return httpx.Response(
                200,
                json={
                    "Answer": [
                        {"data": '"google-site-verification=abc123"'},
                        {"data": '"atlassian-domain-verification=xyz789"'},
                        {"data": '"v=spf1 include:_spf.google.com include:sendgrid.net ~all"'},
                    ]
                },
            )
        if qtype == "MX":
            return httpx.Response(
                200,
                json={"Answer": [{"data": "1 aspmx.l.google.com."}]},
            )
        if qtype == "NS":
            return httpx.Response(
                200,
                json={"Answer": [{"data": "ns1.cloudflare.com."}]},
            )
    if "crt.sh" in url:
        return httpx.Response(
            200,
            json=[
                {
                    "name_value": "api.acme.com\nstatus.acme.com\nokta.acme.com",
                    "not_before": "2026-01-01T00:00:00",
                    "issuer_name": "DigiCert",
                },
                {
                    "name_value": "*.staging.acme.com",
                    "not_before": "2026-06-01T00:00:00",
                    "issuer_name": "Let's Encrypt",
                },
            ],
        )
    if url == "https://acme.com/":
        return httpx.Response(
            200,
            headers={"cf-ray": "12345-DFW", "x-powered-by": "Next.js"},
            text=(
                '<html><head><script src="https://cdn.segment.com/analytics.js"></script>'
                '<script src="https://js.stripe.com/v3/"></script></head>'
                '<body><a href="/subprocessors">Subprocessors</a>'
                '<a href="/careers">Careers</a></body></html>'
            ),
        )
    if url == "https://acme.com/subprocessors":
        return httpx.Response(
            200,
            text=(
                "<html><body><h1>Acme Subprocessors</h1>"
                "<p>We use Amazon Web Services for cloud hosting, Snowflake for analytics, "
                "Datadog for observability, and Anthropic for AI features.</p>"
                "</body></html>"
            ),
        )
    if "stat.ripe.net/data/network-info" in url:
        return httpx.Response(200, json={"data": {"asns": ["714"], "prefix": "17.253.144.0/24"}})
    if "stat.ripe.net/data/whois" in url:
        return httpx.Response(
            200,
            json={
                "data": {
                    "records": [
                        [
                            {"key": "Organization", "value": "Apple Inc. (APPLEC-1-Z)"},
                            {"key": "NetName", "value": "APPLE-WWNET"},
                            {"key": "Country", "value": "US"},
                        ]
                    ]
                }
            },
        )
    if "stat.ripe.net/data/reverse-dns-ip" in url:
        return httpx.Response(200, json={"data": {"result": ["apple.com", "www.apple.com"]}})
    if "peeringdb.com/api/net" in url:
        return httpx.Response(
            200,
            json={"data": [{"name": "Apple Inc.", "website": "https://www.apple.com"}]},
        )
    if "efts.sec.gov/LATEST/search-index" in url:
        return httpx.Response(
            200,
            json={
                "hits": {
                    "total": {"value": 1},
                    "hits": [
                        {
                            "_id": "0001234567-26-000001:primary_doc.xml",
                            "_source": {
                                "ciks": ["0001234567"],
                                "display_names": ["Acme Labs Inc.  (CIK 0001234567)"],
                                "form": "D",
                                "file_date": "2026-10-15",
                                "adsh": "0001234567-26-000001",
                                "biz_locations": ["San Francisco, CA"],
                                "inc_states": ["DE"],
                                "items": ["06B"],
                            },
                        }
                    ],
                }
            },
        )
    if "boards-api.greenhouse.io/v1/boards/acme/jobs" in url:
        return httpx.Response(
            200,
            json={
                "jobs": [
                    {
                        "title": "Senior Data Engineer",
                        "departments": [{"name": "Engineering"}],
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/1",
                        "content": (
                            "<p>Reports to the VP of Data Engineering. "
                            "Build pipelines in Snowflake, dbt, and Apache Kafka on AWS.</p>"
                        ),
                    },
                    {
                        "title": "Enterprise Account Executive",
                        "departments": [{"name": "Sales"}],
                        "absolute_url": "https://boards.greenhouse.io/acme/jobs/2",
                        "content": (
                            "<p>Reporting directly to our Chief Revenue Officer. "
                            "Manage pipeline in Salesforce and Gong.</p>"
                        ),
                    },
                ]
            },
        )
    return httpx.Response(404, text="not found")


@pytest.mark.asyncio
async def test_dns_ct_web_trust_and_unified_probe() -> None:
    gateway, http = _build_gateway(httpx.MockTransport(_mock_transport))
    try:
        preview = plan_probe(
            "acme.com",
            ats=("greenhouse", "acme"),
            company="Acme Labs",
            ip="17.253.144.10",
        )
        assert preview.mode == "preview"
        assert len(preview.calls) == 8

        report = await run_probe(gateway, preview, fresh=True)
        assert report.status == "complete"
        assert report.dmarc_policy == "reject"
        assert report.subdomains_total == 4
        assert "identity_sso" in report.inferred_surfaces
        assert report.trust_center_url == "https://acme.com/subprocessors"

        vendors = {t.vendor: t for t in report.technologies}
        assert "Atlassian" in vendors
        assert vendors["Atlassian"].verification_tier == "protocol_verified"
        assert "Snowflake" in vendors
        # Snowflake appeared in both trust-center (statutory) and ats-intel (published_exact)
        assert vendors["Snowflake"].verification_tier == "statutory"
        assert set(vendors["Snowflake"].providers) == {"trust-center", "ats-intel"}
        assert "Anthropic" in vendors
        assert "Segment" in vendors
        assert "Cloudflare" in vendors

        assert len(report.org_reporting_lines) == 2
        roles = {edge["role"]: edge["reports_to"] for edge in report.org_reporting_lines}
        assert roles["Senior Data Engineer"] == "VP of Data Engineering"
        assert roles["Enterprise Account Executive"] == "Chief Revenue Officer"
        assert report.department_hiring_velocity == {"Engineering": 1, "Sales": 1}

        assert len(report.private_fundings) == 1
        assert report.private_fundings[0]["entity_name"] == "Acme Labs Inc."

        assert report.ip_attribution is not None
        assert report.ip_attribution["organization"] == "Apple Inc."
        assert report.ip_attribution["network_class"] == "enterprise"
    finally:
        await http.close()


def test_ip_validation_rejects_private_addresses() -> None:
    with pytest.raises(ValueError, match="public IP"):
        IpLookupInput(ip="192.168.1.1")
    with pytest.raises(ValueError, match="public IP"):
        IpLookupInput(ip="127.0.0.1")
    assert IpLookupInput(ip="17.253.144.10").ip == "17.253.144.10"


def test_network_classification() -> None:
    assert classify_network("Apple Inc.", "APPLE-WWNET") == "enterprise"
    assert classify_network("Amazon Technologies Inc.", "AT-88-Z") == "hosting_cloud"
    assert classify_network("Comcast Cable Communications", "COMCAST-7922") == "isp_residential"
    assert classify_network("Stanford University", "STANFORD") == "education_gov"


@pytest.mark.asyncio
async def test_individual_adapters_emit_typed_primitives() -> None:
    gateway, http = _build_gateway(httpx.MockTransport(_mock_transport))
    try:
        res = await gateway.execute(
            ExecuteRequest(
                provider="sec-form-d",
                capability="offerings.search",
                options={"query": "Acme Labs", "limit": 5},
            ),
            request_id="test",
        )
        assert res.provenance.source_urls
        payload = json.loads(res.model_dump_json())
        assert payload["data"]["total_hits"] == 1
        assert payload["primitives"][0]["kind"] == "filing"
    finally:
        await http.close()


async def test_a_domain_without_dmarc_still_returns_its_software() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        name = request.url.params.get("name") or ""
        if request.url.params.get("type") == "TXT" and not name.startswith("_dmarc."):
            return httpx.Response(
                200, json={"Answer": [{"data": '"hubspot-domain-verification=x"'}]}
            )
        # DNS over HTTPS leaves Answer out when a name has no such record.
        return httpx.Response(200, json={"Status": 3})

    gateway, http = _build_gateway(httpx.MockTransport(handler))
    try:
        result = await gateway.execute(
            ExecuteRequest(
                provider="dns-tech", capability="records.inspect", options={"domain": "example.com"}
            ),
            request_id="test",
        )
        assert [t["vendor"] for t in result.data["technologies"]] == ["HubSpot"]
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_autonomous_pass2_follows_discovered_ats_and_subprocessors() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://beta.com/":
            return httpx.Response(
                200,
                text=(
                    '<html><body>'
                    '<p>We manage 2,400 units across 8 locations.</p>'
                    '<a href="https://beta.com/privacy/subprocessors-list">Subprocessors</a>'
                    '<a href="https://boards.greenhouse.io/acme/jobs">Careers</a>'
                    '</body></html>'
                ),
            )
        if url == "https://beta.com/privacy/subprocessors-list":
            return httpx.Response(
                200,
                text=(
                    "<html><body><h1>Beta Subprocessors</h1>"
                    "<p>We rely on Snowflake, Datadog, and Stripe to deliver our services.</p>"
                    "</body></html>"
                ),
            )
        return _mock_transport(request)

    gateway, http = _build_gateway(httpx.MockTransport(handler))
    try:
        # Notice: NO --ats and NO --trust-url supplied!
        preview = plan_probe("beta.com")
        report = await run_probe(gateway, preview, fresh=True)
        assert "trust-center:https://beta.com/privacy/subprocessors-list" in report.auto_followed
        assert "ats-intel:greenhouse:acme" in report.auto_followed
        assert report.trust_center_url == "https://beta.com/privacy/subprocessors-list"
        assert len(report.org_reporting_lines) == 2
        metrics = {m["metric"]: m["value"] for m in report.vertical_metrics}
        assert metrics["units"] == 2400
        assert metrics["locations"] == 8
    finally:
        await http.close()


@pytest.mark.asyncio
async def test_batch_csv_probe_and_http_and_local_surfaces(tmp_path: Path) -> None:
    csv_path = tmp_path / "accounts.csv"
    csv_path.write_text("domain,company,ats\nacme.com,Acme Labs,greenhouse:acme\n")

    previews = plan_batch_csv(csv_path)
    assert len(previews) == 1
    assert previews[0].domain == "acme.com"

    gateway, http = _build_gateway(httpx.MockTransport(_mock_transport))
    try:
        reports = await run_batch_probe(gateway, previews, concurrency=2, fresh=True)
        assert len(reports) == 1
        assert reports[0].status == "complete"
    finally:
        await http.close()

    # HTTP /v1/probe preview
    app = create_app(
        Settings(_env_file=None),
        http_transport=httpx.MockTransport(_mock_transport),
        resolve_dns=False,
    )
    with TestClient(app) as client:
        resp = client.post("/v1/probe", json={"domain": "acme.com", "preview": True})
        assert resp.status_code == 200
        assert resp.json()["mode"] == "preview"

    # Python Local.probe() preview
    with Local(
        settings=Settings(_env_file=None),
        transport=httpx.MockTransport(_mock_transport),
        resolve_dns=False,
    ) as local:
        prev = local.probe("acme.com", run=False)
        assert prev.domain == "acme.com"


@pytest.mark.asyncio
async def test_probe_summary_and_markdown_formatters() -> None:
    from pergamon.probe import format_probe_markdown, format_probe_summary

    gateway, http = _build_gateway(httpx.MockTransport(_mock_transport))
    try:
        report = await run_probe(
            gateway,
            plan_probe("acme.com", ats=("greenhouse", "acme"), company="Acme Labs"),
            fresh=True,
        )
        summary = format_probe_summary(report)
        assert "# acme.com (complete)" in summary
        assert "Snowflake [statutory]" in summary
        assert "VP of Data Engineering" in summary

        md = format_probe_markdown(report)
        assert "# Account Dossier: acme.com" in md
        assert "## Tech Stack" in md
        assert "## Stated Org-Chart Reporting Lines" in md
        assert "## Sources" in md
    finally:
        await http.close()


async def _look_up_ip(whois: list[object], peering: httpx.Response) -> dict[str, object]:
    def handler(request: httpx.Request) -> httpx.Response:
        if "peeringdb.com" in request.url.host:
            return peering
        if "whois" in request.url.path:
            return httpx.Response(200, json={"data": {"records": whois}})
        if "reverse-dns-ip" in request.url.path:
            return httpx.Response(200, json={"data": {"result": []}})
        return httpx.Response(200, json={"data": {"asns": ["64500"], "prefix": "17.0.0.0/8"}})

    http = HttpGateway(Settings(), transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await IpCompanyAdapter(http).execute(
            "ip.lookup", IpLookupInput(ip="17.253.144.10"), request_id="test"
        )
    finally:
        await http.close()
    assert isinstance(result.data, dict)
    return result.data


async def test_ip_lookup_tells_unreadable_sources_from_no_owner() -> None:
    none = httpx.Response(200, json={"data": []})
    assert (await _look_up_ip([], none))["organization"] is None
    with pytest.raises(UpstreamError, match="WHOIS"):
        await _look_up_ip([[{"name": "OrgName", "text": "Example"}]], none)
    page = httpx.Response(200, html="<html>Please wait</html>")
    with pytest.raises(UpstreamError, match="PeeringDB"):
        await _look_up_ip([], page)
    named = await _look_up_ip([[{"key": "OrgName", "value": "Example Inc"}]], page)
    assert named["organization"] == "Example Inc"
    assert "PeeringDB could not be read" in str(named["note"])


async def _read(provider: str, capability: str, options: dict, handler):
    gateway, http = _build_gateway(httpx.MockTransport(handler))
    try:
        return await gateway.execute(
            ExecuteRequest(provider=provider, capability=capability, options=options),
            request_id="test",
        )
    finally:
        await http.close()


def _page(text: str):
    return lambda request: httpx.Response(200, text=text)


DNS = ("dns-tech", "records.inspect", {"domain": "example.com"})
CERTIFICATES = ("ct-logs", "subdomains.search", {"domain": "example.com"})
STACK = ("web-tech", "stack.detect", {"domain": "example.com"})
TRUST = ("trust-center", "subprocessors.inspect", {"domain": "example.com"})
BOARD = ("ats-intel", "board.analyze", {"provider": "greenhouse", "board": "example"})


@pytest.mark.parametrize(
    "payload", [{"Status": 2}, {"error": "busy"}, {"Status": 0, "Answer": [{"value": "x"}]}]
)
async def test_an_unread_dns_answer_is_not_a_domain_without_tools(payload) -> None:
    with pytest.raises(UpstreamError, match="could not be read"):
        await _read(*DNS, lambda request: httpx.Response(200, json=payload))


async def test_dns_without_known_tools_stays_empty_and_partial_reads_are_noted() -> None:
    empty = await _read(*DNS, lambda request: httpx.Response(200, json={"Status": 0}))
    assert empty.data["technologies"] == [] and "note" not in empty.data

    def partial(request: httpx.Request) -> httpx.Response:
        if request.url.params["type"] == "MX":
            return httpx.Response(200, json={"Answer": [{"data": "1 aspmx.l.google.com."}]})
        return httpx.Response(200, json={"Status": 2})

    result = await _read(*DNS, partial)
    assert result.data["technology_count"] == 1
    assert "TXT, NS, DMARC records" in result.data["note"]


async def test_certificates_without_host_names_are_not_an_empty_log() -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(*CERTIFICATES, lambda r: httpx.Response(200, json=[{"common": "a"}]))
    with pytest.raises(UpstreamError):
        await _read(*CERTIFICATES, _page("<html>Sorry, something went wrong</html>"))
    empty = await _read(*CERTIFICATES, lambda request: httpx.Response(200, json=[]))
    assert empty.data["total_unique_subdomains"] == 0 and "note" not in empty.data
    rows = [{"common": "a"}, {"name_value": "app.example.com"}]
    partial = await _read(*CERTIFICATES, lambda request: httpx.Response(200, json=rows))
    assert partial.data["returned_count"] == 1 and partial.data["note"].startswith("1 cert")


@pytest.mark.parametrize(
    "html",
    [
        "",
        "<html><head><title>Example</title></head><body><div id='root'></div></body></html>",
        "<html><noscript>Turn on JavaScript</noscript></html>",
        "<html><title>Just a moment...</title><body>Checking</body></html>",
        "<html><body>Access denied</body></html>",
    ],
)
async def test_an_unreadable_homepage_is_not_one_without_tools(html) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(*STACK, _page(html))


async def test_a_homepage_without_known_tools_stays_empty() -> None:
    page = "<html><title>Blocked Drains Ltd</title><body><p>We fix drains.</p></body></html>"
    plain = await _read(*STACK, _page(page))
    assert plain.data["technologies"] == [] and "note" not in plain.data
    shell = await _read(*STACK, _page('<script src="https://js.stripe.com/v3/"></script>'))
    assert shell.data["technology_count"] == 1 and "no readable text" in shell.data["note"]


@pytest.mark.parametrize(
    ("status", "text"),
    [
        (403, "Forbidden"),
        (200, "<title>Just a moment...</title><body>Checking your browser</body>"),
        (200, "<title>Trust Center</title><div id='root'></div>"),
        (200, "<title>Sign in</title><p>Sign in to continue to the portal.</p>"),
    ],
)
async def test_a_blocked_subprocessor_page_is_not_a_missing_one(status, text) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(*TRUST, lambda request: httpx.Response(status, text=text))


LOST = (200, "<title>Oops</title><p>We can't find the page you asked for.</p>")


async def test_missing_subprocessor_pages_stay_not_found() -> None:
    for status, text in ((404, ""), (200, "<title>Page not found</title><p>Sorry.</p>"), LOST):
        result = await _read(
            *TRUST, lambda r, status=status, text=text: httpx.Response(status, text=text)
        )
        assert result.data["found_page"] is False and result.data["subprocessors"] == []

    def to_homepage(request: httpx.Request) -> httpx.Response:
        if request.url.host == "trust.example.com":
            return httpx.Response(404)
        if request.url.path == "/":
            return httpx.Response(200, text="<p>Welcome</p>")
        return httpx.Response(302, headers={"location": "/"})

    assert (await _read(*TRUST, to_homepage)).data["found_page"] is False
    named = await _read(*TRUST, _page("<h1>Subprocessors</h1><p>Example Hosting GmbH</p>"))
    assert named.data["found_page"] is True and "may name others" in named.data["note"].lower()


@pytest.mark.parametrize(
    "payload",
    [
        {"jobs": [{"name": "Data Engineer", "content": "Snowflake", "departments": []}]},
        {"jobs": [{"title": "Data Engineer", "body": "Snowflake", "departments": []}]},
    ],
)
async def test_unread_job_text_is_not_a_board_without_tools(payload) -> None:
    with pytest.raises(UpstreamError):
        await _read(*BOARD, lambda request: httpx.Response(200, json={"error": "busy"}))
    with pytest.raises(UpstreamError, match="not evidence"):
        await _read(*BOARD, lambda request: httpx.Response(200, json=payload))


async def test_boards_without_jobs_or_known_tools_stay_empty() -> None:
    async def board(*jobs: dict):
        rows = [{"departments": []} | job for job in jobs]
        return (await _read(*BOARD, lambda r: httpx.Response(200, json={"jobs": rows}))).data

    none_open = await board()
    assert none_open["jobs_analyzed"] == 0 and "no open jobs" in none_open["note"]
    clerk = {"title": "Clerk", "content": "<p>File papers.</p>"}
    no_tools = await board(clerk)
    assert no_tools["technologies"] == [] and "note" not in no_tools
    # A blank description is the employer's own, not a changed answer.
    blank = await board({"title": "Snowflake Engineer", "content": ""})
    assert blank["technology_count"] == 1 and "1 jobs had no description" in blank["note"]
    partial = await board(clerk, {"title": "Cook"}, {"content": "Snowflake"})
    assert partial["jobs_analyzed"] == 2
    assert "1 jobs had no title" in partial["note"]
    assert "1 jobs had no description" in partial["note"]
