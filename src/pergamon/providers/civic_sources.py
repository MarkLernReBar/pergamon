"""Civic and parliamentary sources: UK Parliament, European Parliament, Canada openparliament,
Houses of the Oireachtas, Brazilian Chamber of Deputies, Scottish Parliament."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from typing import cast

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import (
    AdapterResult,
    CapabilityDescriptor,
    Page,
    ProviderDescriptor,
)
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import (
    as_dict,
    as_list,
    int_value,
    primitive_id,
    text_value,
)
from pergamon.primitives import Event, Person, Primitive, Publication
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_object, named_rows, unread_note

UK_HOSTS = ("members-api.parliament.uk",)
EU_HOSTS = ("data.europarl.europa.eu",)
CANADA_HOSTS = ("api.openparliament.ca",)
OIREACHTAS_HOSTS = ("api.oireachtas.ie",)
CAMARA_HOSTS = ("dadosabertos.camara.leg.br",)
SCOTLAND_HOSTS = ("data.parliament.scot",)

UK_LICENCE = "Open Parliament Licence v3.0"
UK_ATTRIBUTION = "UK Parliament (members data service)"
EU_LICENCE = "CC BY 4.0"
EU_ATTRIBUTION = "© European Union (European Parliament open data portal)"
CANADA_ATTRIBUTION = "openparliament.ca, sourced from House of Commons of Canada records"
OIREACHTAS_LICENCE = "CC BY 4.0"
OIREACHTAS_ATTRIBUTION = "Houses of the Oireachtas"
CAMARA_LICENCE = "Open data terms of the Câmara dos Deputados (Dados Abertos)"
CAMARA_ATTRIBUTION = "Câmara dos Deputados (Brazil)"
SCOTLAND_ATTRIBUTION = "Scottish Parliament (data.parliament.scot open data)"

UK_HOUSE_NAMES = {1: "House of Commons", 2: "House of Lords"}


class UkMembersSearchOptions(BaseModel, extra="forbid"):
    name: str = Field(min_length=2, max_length=100)
    limit: int = Field(default=10, ge=1, le=50)
    skip: int = Field(default=0, ge=0)


class UkMemberGetOptions(BaseModel, extra="forbid"):
    member_id: int = Field(ge=1, le=10_000_000)


class EuMepsSearchOptions(BaseModel, extra="forbid"):
    parliamentary_term: int | None = Field(default=None, ge=1, le=20)
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class CanadaListOptions(BaseModel, extra="forbid"):
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0)


class CanadaVotesListOptions(CanadaListOptions):
    date: str | None = Field(default=None, pattern=r"^\d{4}-\d{2}-\d{2}$")


class OireachtasListOptions(BaseModel, extra="forbid"):
    limit: int = Field(default=10, ge=1, le=50)
    skip: int = Field(default=0, ge=0)


class CamaraDeputiesSearchOptions(BaseModel, extra="forbid"):
    name: str = Field(min_length=2, max_length=80)
    legislature: int | None = Field(default=None, ge=1, le=100)
    items: int = Field(default=10, ge=1, le=100)
    page: int = Field(default=1, ge=1)


class ScotlandMembersSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=60)
    serving_only: bool = True
    limit: int = Field(default=10, ge=1, le=50)


def _entries(payload: JsonValue, context: str) -> list[JsonValue]:
    entries = as_list(payload)
    if entries is None:
        raise UpstreamError(f"Expected array in {context}")
    return entries


def _string_list(value: JsonValue) -> list[str]:
    entries = as_list(value)
    return [str(entry) for entry in entries or [] if isinstance(entry, str)]


def _party(record: dict[str, JsonValue]) -> str | None:
    party = as_dict(record.get("latestParty")) or {}
    return text_value(party.get("name"))


def _uk_record(value: dict[str, JsonValue]) -> dict[str, JsonValue] | None:
    membership = as_dict(value.get("latestHouseMembership")) or {}
    house = int_value(membership.get("house"))
    party = _party(value)
    constituency = text_value(membership.get("membershipFrom"))
    roles: list[str] = []
    if house is not None:
        roles.append(UK_HOUSE_NAMES.get(house, f"House {house}"))
        if house == 1 and constituency:
            roles.append(f"MP for {constituency}")
    member_id = int_value(value.get("id"))
    return {
        "member_id": member_id,
        "display_name": text_value(value.get("nameDisplayAs")),
        "full_title": text_value(value.get("nameFullTitle")),
        "party": party,
        "house": UK_HOUSE_NAMES.get(house or 0),
        "constituency": constituency,
        "membership_start_date": text_value(membership.get("membershipStartDate")),
        "url": f"https://members.parliament.uk/member/{member_id}/contact",
    }


def _uk_records(items: list[JsonValue]) -> list[dict[str, JsonValue]]:
    records: list[dict[str, JsonValue]] = []
    for item in items:
        wrapper = as_dict(item)
        value = as_dict(wrapper.get("value")) if wrapper else None
        record = _uk_record(value) if value is not None else None
        if record is not None:
            records.append(record)
    return records


def _uk_members_result(
    result_json: JsonValue, url: str, status: int, *, query: str, skip: int, limit: int
) -> AdapterResult:
    body = as_object(result_json, context="UK Parliament response")
    items = _entries(body.get("items"), "UK Parliament response items")
    records, note = named_rows(
        _uk_records(items), len(items), "member_id", "display_name", context="UK Parliament"
    )
    total = int_value(body.get("totalResults"))
    return AdapterResult(
        data={"query": query, "members": records, "count": len(records), **note},
        source_urls=[url],
        upstream_status=status,
        page=Page(
            next_cursor=str(skip + limit) if len(items) == limit else None, total=total
        ),
        primitives=_person_primitives(
            "uk-parliament",
            records,
            name_key="display_name",
            reference=lambda r: f"member/{r.get('member_id')}",
            roles=lambda r: _string_list(
                [r.get("party"), r.get("house"), r.get("constituency")]
            ),
            url_key="url",
        ),
        license=UK_LICENCE,
        attribution=UK_ATTRIBUTION,
        cache_ttl_seconds=86_400,
    )


def _person_primitives(
    provider: str,
    records: list[dict[str, JsonValue]],
    *,
    name_key: str,
    reference: Callable[[dict[str, JsonValue]], object],
    roles: Callable[[dict[str, JsonValue]], list[str]] | None = None,
    url_key: str | None = None,
    given_key: str | None = None,
    family_key: str | None = None,
) -> list[Primitive]:
    primitives: list[Primitive] = []
    for record in records:
        fallback = record.get("member_id") or record.get("identifier") or ""
        name = text_value(record.get(name_key)) or str(fallback)
        if not name:
            continue
        primitives.append(
            Person(
                id=primitive_id(provider, reference(record)),
                provider=provider,
                title=name,
                name=name,
                given_name=text_value(record.get(given_key)) if given_key else None,
                family_name=text_value(record.get(family_key)) if family_key else None,
                roles=roles(record) if roles else [],
                url=str(record[url_key]) if url_key and record.get(url_key) else None,
                attributes=dict(record),
            )
        )
    return primitives


class UkParliamentAdapter(SourceAdapter):
    provider_id = "uk-parliament"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="UK Parliament Members",
            description="Members of the UK House of Commons and House of Lords from the official "
            "Parliament members data service.",
            homepage="https://members-api.parliament.uk",
            license=UK_LICENCE,
            attribution=UK_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="members.search",
                    summary="Search MPs and peers by name, with constituency, party and house.",
                    input_model=UkMembersSearchOptions,
                ),
                CapabilityDescriptor(
                    id="members.get",
                    summary="Fetch one member of Parliament by member ID.",
                    input_model=UkMemberGetOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"members.search", "members.get"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "members.search":
            return await self._search(cast(UkMembersSearchOptions, options))
        if capability_id == "members.get":
            return await self._get(cast(UkMemberGetOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _search(self, options: UkMembersSearchOptions) -> AdapterResult:
        result = await self._http.get(
            "https://members-api.parliament.uk/api/Members/search",
            allowed_hosts=UK_HOSTS,
            params={"Name": options.name, "limit": options.limit, "skip": options.skip},
        )
        ensure_success(result, provider=self.provider_id)
        return _uk_members_result(
            result.json(),
            result.url,
            result.status_code,
            query=options.name,
            skip=options.skip,
            limit=options.limit,
        )

    async def _get(self, options: UkMemberGetOptions) -> AdapterResult:
        result = await self._http.get(
            f"https://members-api.parliament.uk/api/Members/{options.member_id}",
            allowed_hosts=UK_HOSTS,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="UK Parliament response")
        value = as_object(body.get("value"), context="UK Parliament member")
        record = _uk_record(value)
        if record is None or record["display_name"] is None:
            raise UpstreamError("UK Parliament member payload did not map to a record")
        return AdapterResult(
            data={"member": record, "count": 1},
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_person_primitives(
                "uk-parliament",
                [record],
                name_key="display_name",
                reference=lambda r: f"member/{r.get('member_id')}",
                roles=lambda r: _string_list(
                    [r.get("party"), r.get("house"), r.get("constituency")]
                ),
                url_key="url",
            ),
            license=UK_LICENCE,
            attribution=UK_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


class EuParliamentAdapter(SourceAdapter):
    provider_id = "eu-parliament"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="European Parliament (MEPs)",
            description="Members of the European Parliament from the official EU Publications "
            "open data portal.",
            homepage="https://data.europarl.europa.eu",
            license=EU_LICENCE,
            attribution=EU_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="meps.search",
                    summary="List MEPs, optionally filtered by parliamentary term.",
                    input_model=EuMepsSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"meps.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "meps.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(EuMepsSearchOptions, options)
        params: dict[str, str | int | float | bool | None] = {
            "format": "application/ld+json",
            "limit": opts.limit,
            "offset": opts.offset,
            "parliamentary-term": opts.parliamentary_term,
        }
        result = await self._http.get(
            "https://data.europarl.europa.eu/api/v2/meps", allowed_hosts=EU_HOSTS, params=params
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="European Parliament response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("data"), "European Parliament response")
        for entry in entries:
            item = as_dict(entry)
            if item is None:
                continue
            identifier = text_value(item.get("identifier"))
            records.append(
                {
                    "identifier": identifier,
                    "label": text_value(item.get("label")),
                    "given_name": text_value(item.get("givenName")),
                    "family_name": text_value(item.get("familyName")),
                    "url": f"https://data.europarl.europa.eu/person/{identifier}"
                    if identifier
                    else None,
                }
            )
        records, note = named_rows(
            records, len(entries), "identifier", "label", context="European Parliament"
        )
        return AdapterResult(
            data={
                "parliamentary_term": opts.parliamentary_term,
                "meps": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(opts.offset + opts.limit) if len(entries) == opts.limit else None
            ),
            primitives=_person_primitives(
                "eu-parliament",
                records,
                name_key="label",
                reference=lambda r: f"person/{r.get('identifier')}",
                given_key="given_name",
                family_key="family_name",
                url_key="url",
            ),
            license=EU_LICENCE,
            attribution=EU_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


class CanadaOpenParliamentAdapter(SourceAdapter):
    provider_id = "canada-openparliament"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="openparliament.ca (Canada)",
            description="Canadian Members of Parliament and House of Commons votes tracked by "
            "openparliament.ca.",
            homepage="https://api.openparliament.ca",
            license="Data from House of Commons of Canada records as republished by "
            "openparliament.ca",
            attribution=CANADA_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="politicians.list",
                    summary="List Canadian MPs with party and riding, paginated.",
                    input_model=CanadaListOptions,
                ),
                CapabilityDescriptor(
                    id="votes.list",
                    summary="List House of Commons divisions, optionally filtered by date.",
                    input_model=CanadaVotesListOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"politicians.list", "votes.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "politicians.list":
            return await self._politicians(cast(CanadaListOptions, options))
        if capability_id == "votes.list":
            return await self._votes(cast(CanadaVotesListOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _politicians(self, options: CanadaListOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.openparliament.ca/politicians/",
            allowed_hosts=CANADA_HOSTS,
            params={"format": "json", "limit": options.limit, "offset": options.offset},
            headers={"User-Agent": CANADA_ATTRIBUTION},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="openparliament response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("objects"), "openparliament response")
        for entry in entries:
            item = as_dict(entry)
            if item is None:
                continue
            slug = text_value(item.get("url"))
            party = as_dict(item.get("current_party")) or {}
            party_names = as_dict(party.get("short_name")) or {}
            riding = as_dict(item.get("current_riding")) or {}
            riding_names = as_dict(riding.get("name")) or {}
            records.append(
                {
                    "slug": slug.strip("/").rsplit("/", maxsplit=1)[-1] if slug else None,
                    "name": text_value(item.get("name")),
                    "party": text_value(party_names.get("en")),
                    "riding": text_value(riding_names.get("en")),
                    "province": text_value(riding.get("province")),
                    "url": f"https://openparliament.ca{slug}" if slug else None,
                }
            )
        records, note = named_rows(
            records, len(entries), "slug", "name", context="openparliament.ca"
        )
        return AdapterResult(
            data={"politicians": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.offset + options.limit)
                if len(entries) == options.limit
                else None
            ),
            primitives=_person_primitives(
                "canada-openparliament",
                records,
                name_key="name",
                reference=lambda r: f"politician/{r.get('slug')}",
                roles=lambda r: _string_list([r.get("party"), r.get("riding")]),
                url_key="url",
            ),
            attribution=CANADA_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )

    async def _votes(self, options: CanadaVotesListOptions) -> AdapterResult:
        params: dict[str, str | int | float | bool | None] = {
            "format": "json",
            "limit": options.limit,
            "offset": options.offset,
            "date": options.date,
        }
        result = await self._http.get(
            "https://api.openparliament.ca/votes/",
            allowed_hosts=CANADA_HOSTS,
            params=params,
            headers={"User-Agent": CANADA_ATTRIBUTION},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="openparliament response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("objects"), "openparliament response")
        for entry in entries:
            item = as_dict(entry)
            if item is None:
                continue
            descriptions = as_dict(item.get("description")) or {}
            session = text_value(item.get("session"))
            number = int_value(item.get("number"))
            records.append(
                {
                    "session": session,
                    "number": number,
                    "date": text_value(item.get("date")),
                    "description": text_value(descriptions.get("en")),
                    "url": f"https://openparliament.ca/votes/{session}/{number}/"
                    if session and number is not None
                    else None,
                }
            )
        records, note = named_rows(
            records, len(entries), "number", "description", context="openparliament.ca"
        )
        primitives: list[Primitive] = []
        for record in records:
            happened = (
                datetime.strptime(str(record["date"]), "%Y-%m-%d") if record.get("date") else None
            )
            description = str(record.get("description") or "House of Commons division")
            primitives.append(
                Event(
                    id=primitive_id(
                        "canada-openparliament",
                        "vote",
                        f"{record['session']}-{record['number']}",
                    ),
                    provider="canada-openparliament",
                    title=description,
                    name=description,
                    start_at=happened,
                    organizer="House of Commons of Canada",
                    url=str(record["url"]) if record.get("url") else None,
                    attributes=dict(record),
                )
            )
        return AdapterResult(
            data={"date": options.date, "votes": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.offset + options.limit)
                if len(entries) == options.limit
                else None
            ),
            primitives=primitives,
            attribution=CANADA_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


def _ireachtas_houses(wrapper: dict[str, JsonValue]) -> list[JsonValue]:
    houses: list[JsonValue] = []
    for membership_entry in as_list(wrapper.get("memberships")) or []:
        outer = as_dict(membership_entry)
        membership = as_dict(outer.get("membership")) if outer else None
        if membership is None:
            continue
        house = as_dict(membership.get("house"))
        show_as = text_value(house.get("showAs")) if house else None
        if show_as:
            houses.append(show_as)
    return houses


def _ireachtas_counts(body: dict[str, JsonValue]) -> int | None:
    head = as_dict(body.get("head"))
    counts = as_dict(head.get("counts")) if head else None
    return int_value(counts.get("resultCount")) if counts else None


class OireachtasAdapter(SourceAdapter):
    provider_id = "ireland-oireachtas"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Houses of the Oireachtas (Ireland)",
            description="Irish TDs, senators, bills and voting divisions from the official "
            "Oireachtas open data API.",
            homepage="https://api.oireachtas.ie",
            license=OIREACHTAS_LICENCE,
            attribution=OIREACHTAS_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="members.list",
                    summary="List current and former members of the Dáil and Seanad, paginated.",
                    input_model=OireachtasListOptions,
                ),
                CapabilityDescriptor(
                    id="legislation.list",
                    summary="List bills before the Oireachtas, most recent first, paginated.",
                    input_model=OireachtasListOptions,
                ),
                CapabilityDescriptor(
                    id="divisions.list",
                    summary="List Dáil and Seanad voting divisions, most recent first.",
                    input_model=OireachtasListOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"members.list", "legislation.list", "divisions.list"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "members.list":
            return await self._members(cast(OireachtasListOptions, options))
        if capability_id == "legislation.list":
            return await self._legislation(cast(OireachtasListOptions, options))
        if capability_id == "divisions.list":
            return await self._divisions(cast(OireachtasListOptions, options))
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _members(self, options: OireachtasListOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.oireachtas.ie/v1/members",
            allowed_hosts=OIREACHTAS_HOSTS,
            params={"limit": options.limit, "skip": options.skip},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Oireachtas response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("results"), "Oireachtas response")
        for entry in entries:
            outer = as_dict(entry)
            wrapper = as_dict(outer.get("member")) if outer else None
            if wrapper is None:
                continue
            records.append(
                {
                    "member_code": text_value(wrapper.get("memberCode")),
                    "full_name": text_value(wrapper.get("fullName")),
                    "last_name": text_value(wrapper.get("lastName")),
                    "houses": _ireachtas_houses(wrapper),
                    "url": text_value(wrapper.get("uri")),
                }
            )
        records, note = named_rows(
            records, len(entries), "member_code", "full_name", context="Oireachtas"
        )
        return AdapterResult(
            data={"skip": options.skip, "members": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.skip + options.limit)
                if len(entries) == options.limit
                else None,
                total=_ireachtas_counts(body),
            ),
            primitives=_person_primitives(
                "ireland-oireachtas",
                records,
                name_key="full_name",
                reference=lambda r: f"member/{r.get('member_code')}",
                roles=lambda r: _string_list(r.get("houses")),
                url_key="url",
            ),
            license=OIREACHTAS_LICENCE,
            attribution=OIREACHTAS_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )

    async def _legislation(self, options: OireachtasListOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.oireachtas.ie/v1/legislation",
            allowed_hosts=OIREACHTAS_HOSTS,
            params={"limit": options.limit, "skip": options.skip},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Oireachtas response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("results"), "Oireachtas response")
        for entry in entries:
            outer = as_dict(entry)
            wrapper = as_dict(outer.get("bill")) if outer else None
            if wrapper is None:
                continue
            records.append(
                {
                    "bill_no": text_value(wrapper.get("billNo")),
                    "bill_year": text_value(wrapper.get("billYear")),
                    "bill_type": text_value(wrapper.get("billType")),
                    "title": text_value(wrapper.get("shortTitle"))
                    or text_value(wrapper.get("longTitle")),
                    "url": text_value(wrapper.get("uri")),
                }
            )
        records, note = named_rows(
            records, len(entries), "bill_no", "title", context="Oireachtas"
        )
        head = as_dict(body.get("head"))
        counts = as_dict(head.get("counts")) if head else None
        total = int_value(counts.get("billCount")) if counts else None
        primitives = [
            Publication(
                id=primitive_id(
                    "ireland-oireachtas", "bill", f"{r.get('bill_year')}/{r.get('bill_no')}"
                ),
                provider="ireland-oireachtas",
                title=str(r.get("title") or f"Bill {r.get('bill_no')} of {r.get('bill_year')}"),
                url=str(r["url"]) if r.get("url") else None,
                attributes=dict(r),
            )
            for r in records
        ]
        return AdapterResult(
            data={"skip": options.skip, "bills": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.skip + options.limit)
                if len(entries) == options.limit
                else None,
                total=total,
            ),
            primitives=primitives,
            license=OIREACHTAS_LICENCE,
            attribution=OIREACHTAS_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )

    async def _divisions(self, options: OireachtasListOptions) -> AdapterResult:
        result = await self._http.get(
            "https://api.oireachtas.ie/v1/divisions",
            allowed_hosts=OIREACHTAS_HOSTS,
            params={"limit": options.limit, "skip": options.skip},
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Oireachtas response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("results"), "Oireachtas response")
        for entry in entries:
            outer = as_dict(entry)
            division = as_dict(outer.get("division")) if outer else None
            if division is None:
                continue
            house = as_dict(division.get("house")) or {}
            subject = as_dict(division.get("subject")) or {}
            tallies = as_dict(division.get("tallies")) or {}
            records.append(
                {
                    "vote_id": text_value(division.get("voteId")),
                    "date": text_value(division.get("date")),
                    "house": text_value(house.get("showAs")),
                    "outcome": text_value(division.get("outcome")),
                    "subject": text_value(subject.get("showAs")),
                    "tallies": {
                        key: value
                        for key, value in tallies.items()
                        if key in {"tallyType", "count", "yesCount", "noCount"}
                    },
                    "url": text_value(division.get("uri")),
                }
            )
        records, note = named_rows(
            records, len(entries), "vote_id", "subject", context="Oireachtas"
        )
        primitives: list[Primitive] = []
        for record in records:
            happened = (
                datetime.strptime(str(record["date"]), "%Y-%m-%d") if record.get("date") else None
            )
            subject_text = str(record.get("subject") or "Oireachtas division")
            primitives.append(
                Event(
                    id=primitive_id(
                        "ireland-oireachtas",
                        "division",
                        f"{record['vote_id']}-{record['date']}",
                    ),
                    provider="ireland-oireachtas",
                    title=subject_text,
                    name=subject_text,
                    start_at=happened,
                    location=str(record["house"]) if record.get("house") else None,
                    organizer="Houses of the Oireachtas",
                    url=str(record["url"]) if record.get("url") else None,
                    attributes=dict(record),
                )
            )
        return AdapterResult(
            data={"skip": options.skip, "divisions": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(
                next_cursor=str(options.skip + options.limit)
                if len(entries) == options.limit
                else None
            ),
            primitives=primitives,
            license=OIREACHTAS_LICENCE,
            attribution=OIREACHTAS_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


class CamaraDeputadosAdapter(SourceAdapter):
    provider_id = "brazil-camara"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Câmara dos Deputados (Brazil)",
            description="Federal deputies of the Brazilian Chamber of Deputies from the official "
            "open data API.",
            homepage="https://dadosabertos.camara.leg.br",
            license=CAMARA_LICENCE,
            attribution=CAMARA_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="deputies.search",
                    summary="Search federal deputies by name, optionally by legislature.",
                    input_model=CamaraDeputiesSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"deputies.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "deputies.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(CamaraDeputiesSearchOptions, options)
        params: dict[str, str | int | float | bool | None] = {
            "nome": opts.name,
            "itens": opts.items,
            "pagina": opts.page,
            "idLegislatura": opts.legislature,
        }
        result = await self._http.get(
            "https://dadosabertos.camara.leg.br/api/v2/deputados",
            allowed_hosts=CAMARA_HOSTS,
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        body = as_object(result.json(), context="Câmara response")
        records: list[dict[str, JsonValue]] = []
        entries = _entries(body.get("dados"), "Câmara response")
        for entry in entries:
            item = as_dict(entry)
            if item is None:
                continue
            records.append(
                {
                    "deputy_id": int_value(item.get("id")),
                    "name": text_value(item.get("nome")),
                    "party": text_value(item.get("siglaPartido")),
                    "state": text_value(item.get("siglaUf")),
                    "legislature": int_value(item.get("idLegislatura")),
                    "url": text_value(item.get("uri")),
                }
            )
        records, note = named_rows(
            records, len(entries), "deputy_id", "name", context="Câmara"
        )
        return AdapterResult(
            data={"query": opts.name, "deputies": records, "count": len(records), **note},
            source_urls=[result.url],
            upstream_status=result.status_code,
            page=Page(next_cursor=str(opts.page + 1) if len(entries) == opts.items else None),
            primitives=_person_primitives(
                "brazil-camara",
                records,
                name_key="name",
                reference=lambda r: f"deputy/{r.get('deputy_id')}",
                roles=lambda r: [f"{r.get('party')}-{r.get('state')}"]
                if r.get("party") and r.get("state")
                else [],
                url_key="url",
            ),
            license=CAMARA_LICENCE,
            attribution=CAMARA_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


class ScotlandParliamentAdapter(SourceAdapter):
    provider_id = "scotland-parliament"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Scottish Parliament (MSPs)",
            description="Members of the Scottish Parliament from the official open data service.",
            homepage="https://data.parliament.scot",
            license="Scottish Parliamentary Corporate Body open data terms",
            attribution=SCOTLAND_ATTRIBUTION,
            capabilities=(
                CapabilityDescriptor(
                    id="members.search",
                    summary="Search MSPs by name over the official member list, with a "
                    "current-member filter.",
                    input_model=ScotlandMembersSearchOptions,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"members.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "members.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(ScotlandMembersSearchOptions, options)
        result = await self._http.get(
            "https://data.parliament.scot/api/members", allowed_hosts=SCOTLAND_HOSTS
        )
        ensure_success(result, provider=self.provider_id)
        entries = _entries(result.json(), "Scottish Parliament response")
        needle = opts.query.casefold()
        records: list[dict[str, JsonValue]] = []
        items = [
            item
            for entry in entries
            if (item := as_dict(entry)) is not None
            and text_value(item.get("ParliamentaryName"))
            and isinstance(item.get("IsCurrent"), bool)
        ]
        note = unread_note(len(entries) - len(items), len(entries), context="Scottish Parliament")
        for item in items:
            if opts.serving_only and item.get("IsCurrent") is not True:
                continue
            haystack = " ".join(
                text
                for text in (
                    text_value(item.get("ParliamentaryName")),
                    text_value(item.get("PreferredName")),
                )
                if text
            ).casefold()
            if needle not in haystack:
                continue
            records.append(
                {
                    "person_id": int_value(item.get("PersonID")),
                    "parliamentary_name": text_value(item.get("ParliamentaryName")),
                    "preferred_name": text_value(item.get("PreferredName")),
                    "is_current": item.get("IsCurrent") is True,
                }
            )
            if len(records) >= opts.limit:
                break
        return AdapterResult(
            data={
                "query": opts.query,
                "serving_only": opts.serving_only,
                "members": records,
                "count": len(records),
                **note,
            },
            source_urls=[result.url],
            upstream_status=result.status_code,
            primitives=_person_primitives(
                "scotland-parliament",
                records,
                name_key="parliamentary_name",
                reference=lambda r: f"msp/{r.get('person_id')}",
                roles=lambda r: ["MSP", "Current member"] if r.get("is_current") else ["MSP"],
            ),
            attribution=SCOTLAND_ATTRIBUTION,
            cache_ttl_seconds=86_400,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [
        UkParliamentAdapter(http),
        EuParliamentAdapter(http),
        CanadaOpenParliamentAdapter(http),
        OireachtasAdapter(http),
        CamaraDeputadosAdapter(http),
        ScotlandParliamentAdapter(http),
    ]
