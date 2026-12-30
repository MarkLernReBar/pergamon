"""Public rank history and disposable-domain membership. No mailbox addresses."""

from __future__ import annotations

import csv
from datetime import UTC, datetime

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Observation, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object, optional_int


class Domain(BaseModel, extra="forbid", str_strip_whitespace=True, str_to_lower=True):
    domain: str = Field(
        max_length=253,
        pattern=r"^([a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?\.)+[a-zA-Z]{2,63}$",
        description="Bare DNS name. Do not supply URLs or email addresses.",
    )


class DomainSignal(SourceAdapter):
    def __init__(self, http: HttpGateway, descriptor: ProviderDescriptor):
        self.http = http
        self.provider_id = descriptor.id
        self.descriptor = descriptor

    def describe(self) -> ProviderDescriptor:
        return self.descriptor

    def primitive_capabilities(self) -> set[str]:
        return {self.descriptor.capabilities[0].id}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id not in self.primitive_capabilities() or not isinstance(options, Domain):
            raise UpstreamError("Expected a domain lookup")
        name = options.domain
        records: list[Primitive] = []
        if self.provider_id == "tranco":
            result = await self.http.get(
                f"https://tranco-list.eu/api/ranks/domain/{name}", allowed_hosts=("tranco-list.eu",)
            )
            ensure_success(result, provider=self.provider_id)
            obj = as_object(result.json())
            if obj.get("domain") != name:
                raise UpstreamError("Rank response domain mismatch")
            for raw in as_list(obj.get("ranks")):
                row = as_object(raw)
                rank = optional_int(row.get("rank"))
                try:
                    when = datetime.strptime(str(row.get("date")), "%Y-%m-%d").replace(tzinfo=UTC)
                except ValueError as exc:
                    raise UpstreamError("Expected a dated rank") from exc
                if rank is None or rank < 1:
                    raise UpstreamError("Invalid rank")
                records.append(
                    Observation(
                        provider=self.provider_id,
                        id=f"tranco:{name}:{when.date()}",
                        title=f"{name} on {when.date()}",
                        metric="tranco_rank",
                        unit="position",
                        value=rank,
                        observed_at=when,
                        url=result.url,
                        identifiers={"domain": name},
                    )
                )
        else:
            result = await self.http.get(
                "https://raw.githubusercontent.com/disposable-email-domains/"
                "disposable-email-domains/main/disposable_email_blocklist.conf",
                allowed_hosts=("raw.githubusercontent.com",),
            )
            ensure_success(result, provider=self.provider_id)
            entries = {
                line.strip().lower()
                for line in result.text.splitlines()
                if line.strip() and not line.startswith("#")
            }
            if not entries or any("." not in row or " " in row or "<" in row for row in entries):
                raise UpstreamError("Invalid disposable-domain list")
            listed = name in entries
            records.append(
                Observation(
                    provider=self.provider_id,
                    id=f"disposable-domains:{name}",
                    title=f"{name} — {'listed' if listed else 'unlisted'}",
                    value=listed,
                    metric="exact_domain_listed",
                    url=result.url,
                    identifiers={"domain": name},
                    summary="Exact match only. An unlisted domain cannot prove mailbox validity.",
                )
            )
        return AdapterResult(
            primitives=records,
            data={
                "domain": name,
                "count": len(records),
                "observations": [r.model_dump(mode="json", exclude_none=True) for r in records],
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        PrefixAdapter(http),
        DomainSignal(
            http,
            ProviderDescriptor(
                id="tranco",
                name="Tranco",
                description="Daily website popularity ranks by domain.",
                homepage="https://tranco-list.eu",
                license="Check Tranco and constituent list terms.",
                attribution="Tranco, Le Pochat et al.",
                capabilities=(
                    CapabilityDescriptor(
                        id="domains.ranks",
                        input_model=Domain,
                        summary="Daily popularity ranks, without visitor counts.",
                    ),
                ),
            ),
        ),
        DomainSignal(
            http,
            ProviderDescriptor(
                id="disposable-domains",
                name="Disposable Email Domains",
                description="Check a domain against a public temporary mail list.",
                homepage="https://github.com/disposable-email-domains/disposable-email-domains",
                license="CC0",
                attribution="Disposable Email Domains contributors",
                capabilities=(
                    CapabilityDescriptor(
                        id="domains.check",
                        input_model=Domain,
                        summary="Check disposable-domain membership. No mailbox test.",
                    ),
                ),
            ),
        ),
    ]


class Prefix(BaseModel, extra="forbid"):
    area_code: str = Field(pattern=r"^[2-9][0-9]{2}$", description="Canadian area code")
    exchange: str = Field(pattern=r"^[2-9][0-9]{2}$", description="Three-digit central office code")


class PrefixAdapter(SourceAdapter):
    provider_id = "cnac"

    def __init__(self, http: HttpGateway):
        self.http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Canadian Numbering Administrator",
            description="Public Canadian phone prefix assignments and exchange areas.",
            homepage="https://cnac.ca",
            license="CNA numbering reports. Check terms before reuse.",
            attribution="Canadian Numbering Administrator",
            capabilities=(
                CapabilityDescriptor(
                    id="prefixes.get",
                    summary="Look up a Canadian numbering block and assigned company.",
                    input_model=Prefix,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"prefixes.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "prefixes.get" or not isinstance(options, Prefix):
            raise UpstreamError("Expected a Canadian numbering prefix")
        npa, nxx = options.area_code, options.exchange
        result = await self.http.get(
            f"https://cnac.ca/data/COCodeStatus_NPA{npa}.csv", allowed_hosts=("cnac.ca",)
        )
        ensure_success(result, provider=self.provider_id)
        reader = csv.DictReader(result.text.lstrip("\ufeff").splitlines())
        if not {"NPA", "CO Code (NXX)", "Status", "Company"}.issubset(reader.fieldnames or ()):
            raise UpstreamError("Expected a Canadian prefix assignment report")
        listed = False
        for row in reader:
            listed = listed or row["NPA"] == npa
            if row["NPA"] != npa or row["CO Code (NXX)"] != nxx:
                continue
            prefix = f"{npa}-{nxx}"
            record: dict[str, JsonValue] = {
                k: row[k]
                for k in ("Company", "Status", "Exchange Area", "Province", "OCN")
                if row.get(k)
            }
            if not row.get("Status"):
                raise UpstreamError("Missing prefix status")
            return AdapterResult(
                data=record,
                primitives=[
                    Observation(
                        id=f"cnac:{prefix}",
                        provider=self.provider_id,
                        title=f"{prefix} · {row['Status']}",
                        metric="block_assignment",
                        value=record,
                        identifiers={"prefix": prefix},
                        url=result.url,
                        summary="Ported numbers can have a different carrier.",
                    )
                ],
                source_urls=[result.url],
                upstream_status=result.status_code,
            )
        if not listed:
            raise UpstreamError(
                f"The report lists no prefix in area code {npa}, so this is not evidence that the "
                "prefix is unassigned"
            )
        raise ResourceNotFound("Prefix missing from this area code report")
