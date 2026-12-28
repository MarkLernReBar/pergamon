"""GLEIF Level 2 parent relationships and parent reporting exceptions for one LEI.

GLEIF publishes "who owns whom" for two separate roles, the direct accounting
consolidation parent and the ultimate accounting consolidation parent. For each
role a record either links to a relationship record naming a parent LEI, links
to a reporting exception that states why no parent LEI is reported, or links to
neither. These are accounting-consolidation parents. They are not beneficial
ownership, and a record with neither a parent nor an exception does not prove
that the entity has no parent.

The record of a branch can link a third relationship, which names the head office. That one is read
too, and is kept apart from the parents.

Every request is built from the validated child LEI, or from a parent LEI read
from a relationship record that names the child as its start node. Links in
the upstream payload are used only to learn which kind of answer exists. They
are never fetched.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Literal

from pydantic import BaseModel, Field, JsonValue

from pergamon.contracts import AdapterResult
from pergamon.errors import PergamonError, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import as_dict, as_list, parse_datetime, primitive_id, string_value
from pergamon.primitives import Entity, Organization, Primitive
from pergamon.providers.utils import as_object

PROVIDER_ID = "gleif"
HOST = "api.gleif.org"
BASE_URL = f"https://{HOST}/api/v1/lei-records"
ATTRIBUTION = "Global Legal Entity Identifier Foundation"
LEI_PATTERN = r"^[A-Za-z0-9]{20}$"
_LEI = re.compile(r"^[A-Z0-9]{20}$")

SCOPE = (
    "This answer gives the accounting-consolidation parents in GLEIF Level 2: the direct parent "
    "and the ultimate parent, each as a parent LEI or as a reporting exception. It is not "
    "beneficial ownership. A role with neither a parent nor an exception is unknown, not proof "
    "that the entity has no parent. head_office is filled only for a branch and is no accounting "
    "parent. Fund relationships, which GLEIF also publishes, are not read."
)

Role = Literal["direct", "ultimate"]
RoleStatus = Literal[
    "parent_reported",
    "reporting_exception",
    "not_published",
    "conflicting",
    "lookup_failed",
]
HeadOfficeStatus = Literal["head_office_reported", "not_published", "lookup_failed"]


class GLEIFParentsOptions(BaseModel, extra="forbid"):
    lei: str = Field(pattern=LEI_PATTERN)


class GLEIFParty(BaseModel):
    lei: str
    record_found: bool = True
    legal_name: str | None = None
    country: str | None = None
    jurisdiction: str | None = None
    registration_status: str | None = None
    entity_status: str | None = None
    # BRANCH, GENERAL, FUND and so on, as GLEIF writes it.
    entity_category: str | None = None
    last_updated: str | None = None


class GLEIFRelationship(BaseModel):
    type: str
    status: str | None = None
    valid_from: str | None = None
    periods: list[dict[str, JsonValue]] = Field(default_factory=list)
    record_status: str | None = None
    last_updated: str | None = None
    corroboration_level: str | None = None
    corroboration_documents: str | None = None


class GLEIFReportingException(BaseModel):
    category: str
    reason: str | None = None
    # Published only for reason NO_LEI, where it names a parent entity that has no LEI.
    reference: str | None = None
    valid_from: str | None = None
    valid_to: str | None = None


class GLEIFLookupFailure(BaseModel):
    code: str
    message: str
    retryable: bool = False
    upstream_status: int | None = None


class GLEIFRoleResult(BaseModel):
    role: Role
    category: str
    status: RoleStatus
    parent: GLEIFParty | None = None
    relationship: GLEIFRelationship | None = None
    reporting_exception: GLEIFReportingException | None = None
    failure: GLEIFLookupFailure | None = None


class GLEIFHeadOffice(BaseModel):
    status: HeadOfficeStatus
    head_office: GLEIFParty | None = None
    relationship: GLEIFRelationship | None = None
    failure: GLEIFLookupFailure | None = None


class GLEIFParentsData(BaseModel):
    lei: str
    child: GLEIFParty
    direct_parent: GLEIFRoleResult
    ultimate_parent: GLEIFRoleResult
    # null for an entity that is no branch.
    head_office: GLEIFHeadOffice | None = None
    complete: bool
    scope: str = SCOPE


@dataclass(frozen=True, slots=True)
class _Relation:
    link_key: str
    relationship_path: str
    relationship_type: str


@dataclass(frozen=True, slots=True)
class _RoleSpec(_Relation):
    role: Role
    exception_path: str
    category: str


_ROLES: tuple[_RoleSpec, ...] = (
    _RoleSpec(
        "direct-parent",
        "direct-parent-relationship",
        "IS_DIRECTLY_CONSOLIDATED_BY",
        "direct",
        "direct-parent-reporting-exception",
        "DIRECT_ACCOUNTING_CONSOLIDATION_PARENT",
    ),
    _RoleSpec(
        "ultimate-parent",
        "ultimate-parent-relationship",
        "IS_ULTIMATELY_CONSOLIDATED_BY",
        "ultimate",
        "ultimate-parent-reporting-exception",
        "ULTIMATE_ACCOUNTING_CONSOLIDATION_PARENT",
    ),
)
_HEAD_OFFICE = _Relation("head-office", "head-office-relationship", "IS_INTERNATIONAL_BRANCH_OF")


class GLEIFParents:
    """Reads one child record and the Level 2 answers it advertises for each role."""

    def __init__(self, http: HttpGateway) -> None:
        self._http = http

    async def execute(self, options: GLEIFParentsOptions) -> AdapterResult:
        child_lei = options.lei.upper()
        source_urls: list[str] = []
        child_record = await self._record(child_lei, source_urls)
        if child_record is None:
            raise ResourceNotFound(f"GLEIF LEI record not found: {child_lei}")
        child = _party(child_lei, child_record)
        relationships = as_dict(child_record.get("relationships"))
        if not relationships:
            raise UpstreamError(
                "GLEIF sent no relationships for this record, so it is not evidence that no "
                "parent is published"
            )

        results: dict[Role, GLEIFRoleResult] = {}
        relationship_parents: dict[Role, str] = {}
        for spec in _ROLES:
            try:
                result = await self._role(child_lei, spec, relationships, source_urls)
            except PergamonError as error:
                result = GLEIFRoleResult(
                    role=spec.role,
                    category=spec.category,
                    status="lookup_failed",
                    failure=_failure(error),
                )
            results[spec.role] = result
            if result.status == "parent_reported" and result.parent is not None:
                relationship_parents[spec.role] = result.parent.lei

        head_office = await self._head_office(child, relationships, source_urls)
        read_office = head_office is not None and head_office.head_office is not None
        if not read_office and all(r.status == "lookup_failed" for r in results.values()):
            failure = results["direct"].failure
            raise UpstreamError(
                "GLEIF parent lookups failed for both the direct and the ultimate parent: "
                f"{failure.message if failure else 'unknown failure'}",
                upstream_status=failure.upstream_status if failure else None,
            )

        parties: dict[str, GLEIFParty] = {}
        for parent_lei in dict.fromkeys(relationship_parents.values()):
            try:
                record = await self._record(parent_lei, source_urls)
            except PergamonError as error:
                parties[parent_lei] = GLEIFParty(lei=parent_lei, record_found=False)
                results = _mark_parent_failure(results, parent_lei, error)
                continue
            parties[parent_lei] = (
                _party(parent_lei, record)
                if record is not None
                else GLEIFParty(lei=parent_lei, record_found=False)
            )
        for role, parent_lei in relationship_parents.items():
            results[role] = results[role].model_copy(update={"parent": parties[parent_lei]})

        data = GLEIFParentsData(
            lei=child_lei,
            child=child,
            direct_parent=results["direct"],
            ultimate_parent=results["ultimate"],
            head_office=head_office,
            complete=all(r.failure is None for r in results.values())
            and (head_office is None or head_office.failure is None)
            and all(p.record_found for p in parties.values()),
        )
        return AdapterResult(
            data=data.model_dump(mode="json"),
            source_urls=list(dict.fromkeys(source_urls)),
            primitives=_primitives(data, parties),
            attribution=ATTRIBUTION,
            # A partial answer from a transient failure must not be served from cache.
            cache_ttl_seconds=None if data.complete else 0,
            partial=not data.complete,
        )

    async def _record(self, lei: str, source_urls: list[str]) -> dict[str, JsonValue] | None:
        result = await self._http.get(f"{BASE_URL}/{lei}", allowed_hosts=(HOST,))
        if result.status_code == 404:
            return None
        ensure_success(result, provider=PROVIDER_ID)
        data = as_object(as_object(result.json(), context="GLEIF record").get("data"))
        if string_value(data.get("id")) != lei:
            raise UpstreamError(f"GLEIF returned a record that is not {lei}")
        source_urls.append(result.url)
        return data

    async def _role(
        self,
        child_lei: str,
        spec: _RoleSpec,
        relationships: dict[str, JsonValue],
        source_urls: list[str],
    ) -> GLEIFRoleResult:
        entry = relationships.get(spec.link_key)
        links = as_dict((as_dict(entry) or {}).get("links")) or {}
        if entry is not None and not links:
            raise UpstreamError(f"GLEIF {spec.link_key} could not be read")
        has_relationship = "relationship-record" in links
        has_exception = "reporting-exception" in links
        if not has_relationship and not has_exception:
            return GLEIFRoleResult(role=spec.role, category=spec.category, status="not_published")

        relationship: GLEIFRelationship | None = None
        parent: GLEIFParty | None = None
        exception: GLEIFReportingException | None = None
        if has_relationship:
            relationship, parent_lei = await self._relationship(child_lei, spec, source_urls)
            parent = GLEIFParty(lei=parent_lei, record_found=False)
        if has_exception:
            exception = await self._exception(child_lei, spec, source_urls)
        status: RoleStatus = (
            "conflicting"
            if has_relationship and has_exception
            else "parent_reported"
            if has_relationship
            else "reporting_exception"
        )
        return GLEIFRoleResult(
            role=spec.role,
            category=spec.category,
            status=status,
            parent=parent,
            relationship=relationship,
            reporting_exception=exception,
        )

    async def _head_office(
        self,
        child: GLEIFParty,
        relationships: dict[str, JsonValue],
        source_urls: list[str],
    ) -> GLEIFHeadOffice | None:
        """The head office of a branch. None for another kind of entity."""
        entry = relationships.get(_HEAD_OFFICE.link_key)
        if entry is None:
            if child.entity_category != "BRANCH":
                return None
            return GLEIFHeadOffice(status="not_published")
        office: GLEIFParty | None = None
        relationship: GLEIFRelationship | None = None
        failure: GLEIFLookupFailure | None = None
        try:
            if not (as_dict(entry) or {}).get("links"):
                raise UpstreamError(f"GLEIF {_HEAD_OFFICE.link_key} could not be read")
            relationship, lei = await self._relationship(child.lei, _HEAD_OFFICE, source_urls)
            office = GLEIFParty(lei=lei, record_found=False)
            if record := await self._record(lei, source_urls):
                office = _party(lei, record)
            else:
                failure = _failure(ResourceNotFound(f"GLEIF has no record of head office {lei}"))
        except PergamonError as error:
            failure = _failure(error)
        return GLEIFHeadOffice(
            status="head_office_reported" if office else "lookup_failed",
            head_office=office,
            relationship=relationship,
            failure=failure,
        )

    async def _relationship(
        self, child_lei: str, spec: _Relation, source_urls: list[str]
    ) -> tuple[GLEIFRelationship, str]:
        result = await self._http.get(
            f"{BASE_URL}/{child_lei}/{spec.relationship_path}", allowed_hosts=(HOST,)
        )
        ensure_success(result, provider=PROVIDER_ID)
        attributes = as_object(
            as_object(as_object(result.json(), context="GLEIF relationship").get("data")).get(
                "attributes"
            ),
            context="GLEIF relationship attributes",
        )
        relation = as_object(attributes.get("relationship"), context="GLEIF relationship")
        relation_type = string_value(relation.get("type"))
        if relation_type != spec.relationship_type:
            raise UpstreamError(
                f"GLEIF {spec.relationship_path} returned relationship type {relation_type!r}, "
                f"expected {spec.relationship_type}"
            )
        start = as_dict(relation.get("startNode")) or {}
        end = as_dict(relation.get("endNode")) or {}
        if string_value(start.get("id")) != child_lei:
            raise UpstreamError(f"GLEIF {spec.relationship_path} does not start at {child_lei}")
        parent_lei = (string_value(end.get("id")) or "").upper()
        if string_value(end.get("type")) != "LEI" or not _LEI.match(parent_lei):
            raise UpstreamError(f"GLEIF {spec.relationship_path} does not end at a valid LEI")
        registration = as_dict(attributes.get("registration")) or {}
        periods = [
            period for item in as_list(relation.get("periods")) or [] if (period := as_dict(item))
        ]
        source_urls.append(result.url)
        return (
            GLEIFRelationship(
                type=relation_type,
                status=string_value(relation.get("status")),
                valid_from=string_value(attributes.get("validFrom")),
                periods=periods,
                record_status=string_value(registration.get("status")),
                last_updated=string_value(registration.get("lastUpdateDate")),
                corroboration_level=string_value(registration.get("corroborationLevel")),
                corroboration_documents=string_value(registration.get("corroborationDocuments")),
            ),
            parent_lei,
        )

    async def _exception(
        self, child_lei: str, spec: _RoleSpec, source_urls: list[str]
    ) -> GLEIFReportingException:
        result = await self._http.get(
            f"{BASE_URL}/{child_lei}/{spec.exception_path}", allowed_hosts=(HOST,)
        )
        ensure_success(result, provider=PROVIDER_ID)
        attributes = as_object(
            as_object(as_object(result.json(), context="GLEIF exception").get("data")).get(
                "attributes"
            ),
            context="GLEIF exception attributes",
        )
        category = string_value(attributes.get("category"))
        if category != spec.category:
            raise UpstreamError(
                f"GLEIF {spec.exception_path} returned category {category!r}, "
                f"expected {spec.category}"
            )
        if string_value(attributes.get("lei")) != child_lei:
            raise UpstreamError(f"GLEIF {spec.exception_path} is not for {child_lei}")
        reason = string_value(attributes.get("reason"))
        source_urls.append(result.url)
        return GLEIFReportingException(
            category=category,
            reason=reason,
            # Other reasons can carry text about a person or an undisclosed party. Drop it.
            reference=string_value(attributes.get("reference")) if reason == "NO_LEI" else None,
            valid_from=string_value(attributes.get("validFrom")),
            valid_to=string_value(attributes.get("validTo")),
        )


def _failure(error: PergamonError) -> GLEIFLookupFailure:
    return GLEIFLookupFailure(
        code=error.code,
        message=error.message,
        retryable=error.retryable,
        upstream_status=error.upstream_status,
    )


def _mark_parent_failure(
    results: dict[Role, GLEIFRoleResult], parent_lei: str, error: PergamonError
) -> dict[Role, GLEIFRoleResult]:
    failure = GLEIFLookupFailure(
        code=error.code,
        message=f"Parent record {parent_lei} could not be read: {error.message}",
        retryable=error.retryable,
        upstream_status=error.upstream_status,
    )
    return {
        role: (
            result.model_copy(update={"failure": failure})
            if result.parent is not None and result.parent.lei == parent_lei
            else result
        )
        for role, result in results.items()
    }


def _party(lei: str, record: dict[str, JsonValue]) -> GLEIFParty:
    attributes = as_dict(record.get("attributes")) or {}
    entity = as_dict(attributes.get("entity")) or {}
    legal_name = as_dict(entity.get("legalName")) or {}
    address = as_dict(entity.get("legalAddress")) or {}
    registration = as_dict(attributes.get("registration")) or {}
    return GLEIFParty(
        lei=lei,
        legal_name=string_value(legal_name.get("name")),
        country=string_value(address.get("country")),
        jurisdiction=string_value(entity.get("jurisdiction")),
        registration_status=string_value(registration.get("status")),
        entity_status=string_value(entity.get("status")),
        entity_category=string_value(entity.get("category")),
        last_updated=string_value(registration.get("lastUpdateDate")),
    )


def _organization(
    party: GLEIFParty, *, role: str, head_office: GLEIFParty | None = None
) -> Organization:
    name = party.legal_name or party.lei
    labels = [value for value in (party.entity_status, party.registration_status) if value]
    return Organization(
        id=primitive_id(PROVIDER_ID, party.lei),
        provider=PROVIDER_ID,
        title=name,
        name=name,
        legal_name=party.legal_name,
        jurisdiction=party.jurisdiction,
        url=f"{BASE_URL}/{party.lei}",
        identifiers={"lei": party.lei},
        labels=labels,
        updated_at=parse_datetime(party.last_updated),
        attributes={
            "role": role,
            "country": party.country,
            "registration_status": party.registration_status,
            "entity_status": party.entity_status,
            "record_found": party.record_found,
            "entity_category": party.entity_category,
            "last_updated": party.last_updated,
            **({"head_office_lei": head_office.lei} if head_office else {}),
        },
    )


def _primitives(data: GLEIFParentsData, parties: dict[str, GLEIFParty]) -> list[Primitive]:
    office = data.head_office.head_office if data.head_office else None
    primitives: list[Primitive] = [_organization(data.child, role="child", head_office=office)]
    seen: set[str] = {data.lei}
    if office is not None:
        seen.add(office.lei)
        primitives.append(_organization(office, role="head_office"))
    for result in (data.direct_parent, data.ultimate_parent):
        party = result.parent
        if party is not None and party.lei not in seen:
            seen.add(party.lei)
            primitives.append(_organization(parties.get(party.lei, party), role="parent"))
        primitives.append(_role_entity(data.lei, result))
    return primitives


def _role_entity(child_lei: str, result: GLEIFRoleResult) -> Entity:
    label = f"{result.role.capitalize()} accounting parent of {child_lei}"
    attributes: dict[str, JsonValue] = {
        "role": result.role,
        "category": result.category,
        "status": result.status,
        "child_lei": child_lei,
        "parent_lei": result.parent.lei if result.parent else None,
    }
    identifiers = {"lei": child_lei}
    if result.parent is not None:
        identifiers["parent_lei"] = result.parent.lei
    if result.relationship is not None:
        attributes["relationship_type"] = result.relationship.type
        attributes["relationship_status"] = result.relationship.status
        attributes["record_status"] = result.relationship.record_status
        attributes["periods"] = list(result.relationship.periods)
    if result.reporting_exception is not None:
        attributes["exception_reason"] = result.reporting_exception.reason
        attributes["exception_reference"] = result.reporting_exception.reference
    if result.failure is not None:
        attributes["failure_code"] = result.failure.code
        attributes["failure_message"] = result.failure.message
    entity_type = {
        "parent_reported": "lei_parent_relationship",
        "reporting_exception": "lei_parent_reporting_exception",
        "conflicting": "lei_parent_conflict",
        "not_published": "lei_parent_not_published",
        "lookup_failed": "lei_parent_lookup_failed",
    }[result.status]
    return Entity(
        id=primitive_id(PROVIDER_ID, f"{result.role}-parent", child_lei),
        provider=PROVIDER_ID,
        title=f"{label}: {result.status.replace('_', ' ')}",
        entity_type=entity_type,
        name=label,
        identifiers=identifiers,
        published_at=parse_datetime(
            result.relationship.valid_from if result.relationship else None
        ),
        attributes=attributes,
    )
