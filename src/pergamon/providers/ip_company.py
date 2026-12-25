"""Zero-key IP-to-company de-anonymization (WebSights alternative).

Correlates RIPEstat BGP network info, RIR WHOIS, reverse DNS (PTR), and PeeringDB
to attribute a public IPv4/IPv6 address to its operating organization and classify
whether the block is enterprise, cloud/hosting, residential ISP, or education/gov.
"""

from __future__ import annotations

import asyncio
import ipaddress
import re
from datetime import UTC, datetime
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import PergamonError, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

NetworkClass = Literal["enterprise", "hosting_cloud", "isp_residential", "education_gov", "unknown"]

_CLOUD_HOSTING_KEYWORDS = (
    "amazon",
    "aws",
    "google cloud",
    "microsoft azure",
    "digitalocean",
    "linode",
    "akamai",
    "cloudflare",
    "fastly",
    "hetzner",
    "ovh",
    "vultr",
    "oracle cloud",
    "alibaba",
    "tencent",
    "scaleway",
    "rackspace",
    "godaddy",
    "leaseweb",
    "choopa",
    "m247",
    "datacamp",
)

_ISP_KEYWORDS = (
    "comcast",
    "xfinity",
    "charter",
    "spectrum",
    "at&t",
    "att-internet",
    "verizon",
    "t-mobile",
    "cox communications",
    "centurylink",
    "lumen",
    "frontier",
    "optimum",
    "altice",
    "rogers",
    "bell canada",
    "telus",
    "bt-central",
    "virgin media",
    "deutsche telekom",
    "vodafone",
    "orange s.a",
    "telefonica",
    "ntt communications",
    "telstra",
    "starlink",
    "spacex",
)

_EDU_GOV_KEYWORDS = (
    "university",
    "college",
    "school district",
    "institute of technology",
    "department of",
    "government",
    "ministry of",
    "federal",
    "municipal",
    "city of ",
    "state of ",
    "county of ",
)


class IpLookupInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    ip: str = Field(
        max_length=64,
        description="Public IPv4 or IPv6 address to attribute to an organization.",
    )

    @field_validator("ip")
    @classmethod
    def _validate_public_ip(cls, value: str) -> str:
        try:
            addr = ipaddress.ip_address(value)
        except ValueError as exc:
            raise ValueError("Must be a valid IPv4 or IPv6 address.") from exc
        if addr.is_private or addr.is_loopback or addr.is_link_local or addr.is_reserved:
            raise ValueError("Only globally routable public IP addresses can be looked up.")
        return str(addr)


def classify_network(org_name: str | None, net_name: str | None = None) -> NetworkClass:
    combined = f"{org_name or ''} {net_name or ''}".lower().strip()
    if not combined:
        return "unknown"
    if any(k in combined for k in _EDU_GOV_KEYWORDS):
        return "education_gov"
    if any(k in combined for k in _CLOUD_HOSTING_KEYWORDS):
        return "hosting_cloud"
    if any(k in combined for k in _ISP_KEYWORDS):
        return "isp_residential"
    return "enterprise"


def _extract_whois_fields(payload: dict[str, JsonValue]) -> dict[str, str]:
    fields: dict[str, str] = {}
    data = as_object(payload.get("data"))
    records = as_list(data.get("records"))
    for record_group in records:
        for raw_entry in as_list(record_group):
            entry = as_object(raw_entry)
            key = entry.get("key")
            val = entry.get("value")
            if isinstance(key, str) and isinstance(val, str) and val.strip():
                norm = key.strip().lower()
                if norm not in fields:
                    fields[norm] = val.strip()
    if any(records) and not fields:
        raise UpstreamError("RIPEstat sent WHOIS records that could not be read")
    return fields


def _clean_org_name(raw: str | None) -> str | None:
    if not raw:
        return None
    # Strip trailing ARIN handle suffix like "Apple Inc. (APPLEC-1-Z)"
    cleaned = re.sub(r"\s*\([A-Z0-9-]{3,}\)\s*$", "", raw).strip()
    return cleaned or raw.strip()


class IpCompanyAdapter(SourceAdapter):
    """Attribute public IP addresses to organizations using RIPEstat BGP/WHOIS/rDNS + PeeringDB."""

    provider_id = "ip-company"
    discovery_hosts = ("stat.ripe.net", "www.peeringdb.com")

    def __init__(self, http: HttpGateway) -> None:
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="IP-to-Company Resolution (RIPEstat + PeeringDB)",
            description=(
                "Resolve a public IP address to its BGP ASN, CIDR prefix, RIR WHOIS "
                "organization, PeeringDB profile, reverse DNS hostnames, and network class."
            ),
            homepage="https://stat.ripe.net/",
            license="Public RIPEstat and PeeringDB routing/registry metadata.",
            attribution="RIPE NCC RIPEstat & PeeringDB",
            capabilities=(
                CapabilityDescriptor(
                    id="ip.lookup",
                    input_model=IpLookupInput,
                    summary="Attribute a public IPv4/IPv6 address to its operating organization.",
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"ip.lookup"}

    async def _get_json(self, url: str) -> tuple[dict[str, JsonValue], str]:
        result = await self.http.get(url, allowed_hosts=self.discovery_hosts)
        ensure_success(result, provider=self.provider_id)
        return as_object(result.json()), result.url

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "ip.lookup" or not isinstance(options, IpLookupInput):
            raise UpstreamError("Expected ip.lookup with a public IP address")
        ip = options.ip
        net_url = f"https://stat.ripe.net/data/network-info/data.json?resource={ip}"
        whois_url = f"https://stat.ripe.net/data/whois/data.json?resource={ip}"
        rdns_url = f"https://stat.ripe.net/data/reverse-dns-ip/data.json?resource={ip}"

        (net_payload, net_src), (whois_payload, whois_src), (rdns_payload, rdns_src) = (
            await asyncio.gather(
                self._get_json(net_url),
                self._get_json(whois_url),
                self._get_json(rdns_url),
            )
        )

        source_urls = [net_src, whois_src, rdns_src]

        net_data = as_object(net_payload.get("data"))
        asns = [str(a) for a in as_list(net_data.get("asns")) if isinstance(a, (str, int))]
        prefix = net_data.get("prefix")
        prefix_str = prefix if isinstance(prefix, str) else None

        whois_fields = _extract_whois_fields(whois_payload)
        whois_org = _clean_org_name(
            whois_fields.get("organization")
            or whois_fields.get("orgname")
            or whois_fields.get("org-name")
            or whois_fields.get("descr")
            or whois_fields.get("owner")
        )
        net_name = whois_fields.get("netname")
        country = whois_fields.get("country")

        rdns_data = as_object(rdns_payload.get("data"))
        rdns_hosts = [
            str(h).strip().lower()
            for h in as_list(rdns_data.get("result"))
            if isinstance(h, str) and h.strip()
        ]

        peering_name: str | None = None
        peering_website: str | None = None
        peering_error: PergamonError | None = None
        if asns:
            asn_num = re.sub(r"^AS", "", asns[0], flags=re.I)
            if asn_num.isdigit():
                pdb_url = f"https://www.peeringdb.com/api/net?asn={asn_num}"
                try:
                    pdb_payload, pdb_src = await self._get_json(pdb_url)
                    source_urls.append(pdb_src)
                    pdb_rows = as_list(pdb_payload.get("data"))
                    if pdb_rows:
                        first = as_object(pdb_rows[0])
                        name_val = first.get("name")
                        if isinstance(name_val, str) and name_val.strip():
                            peering_name = name_val.strip()
                        web_val = first.get("website")
                        if isinstance(web_val, str) and web_val.strip():
                            peering_website = web_val.strip()
                except PergamonError as exc:
                    peering_error = exc

        org_name = peering_name or whois_org
        if org_name is None and peering_error is not None:
            raise UpstreamError(
                "PeeringDB could not be read and WHOIS names no organization, so this is not "
                "evidence that the address has no owner"
            ) from peering_error
        network_class = classify_network(org_name, net_name)
        now = datetime.now(UTC)

        primitives: list[Primitive] = []
        if org_name:
            primitives.append(
                Organization(
                    provider=self.provider_id,
                    id=f"{self.provider_id}:ip:{ip}",
                    title=org_name,
                    name=org_name,
                    website=peering_website,
                    jurisdiction=country,
                    url=whois_src,
                    identifiers={
                        "ip": ip,
                        **({"asn": f"AS{asns[0]}"} if asns else {}),
                        **({"cidr": prefix_str} if prefix_str else {}),
                    },
                    labels=[network_class, "protocol_verified"],
                    attributes={
                        "network_class": network_class,
                        "net_name": net_name,
                        "rdns_sample": rdns_hosts[:10],
                        "verification_tier": "protocol_verified",
                    },
                )
            )

        primitives.append(
            Observation(
                provider=self.provider_id,
                id=f"{self.provider_id}:obs:{ip}",
                title=f"{ip} -> {org_name or 'unattributed'} ({network_class})",
                metric="ip_network_attribution",
                value=org_name or "unattributed",
                observed_at=now,
                url=net_src,
                identifiers={"ip": ip, **({"asn": f"AS{asns[0]}"} if asns else {})},
                labels=[network_class, "protocol_verified"],
                dimensions={
                    "prefix": prefix_str,
                    "asns": asns,
                    "network_class": network_class,
                    "website": peering_website,
                    "rdns_count": len(rdns_hosts),
                    "verification_tier": "protocol_verified",
                },
            )
        )

        return AdapterResult(
            primitives=primitives,
            data={
                "ip": ip,
                "organization": org_name,
                "website": peering_website,
                "network_class": network_class,
                "asns": asns,
                "prefix": prefix_str,
                "net_name": net_name,
                "country": country,
                "rdns_hosts": rdns_hosts[:20],
                "verification_tier": "protocol_verified",
                **(
                    {"note": "PeeringDB could not be read, so a missing website is not proof."}
                    if peering_error
                    else {}
                ),
            },
            source_urls=source_urls,
            upstream_status=200,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [IpCompanyAdapter(http)]
