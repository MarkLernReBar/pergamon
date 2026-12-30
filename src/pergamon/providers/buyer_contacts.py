"""Published buyer contact points of one UK Contracts Finder notice (OCDS release).

Contracts Finder publishes every notice as an Open Contracting Data Standard release at
``/Published/Notice/releases/{notice id}.json``. The ``parties`` array carries the
organisations named on the notice with their roles and, where the buyer typed one in,
a ``contactPoint``. This helper reads exactly one release by its published notice id
(the ``item.id`` GUID that ``notices.search`` returns) and reports the contact points of
the parties that the release itself binds to the buyer or procuring-entity role.

What a result does and does not say:

- the contact details are what the buyer published on that notice, on the notice's
  publication date. They are not checked for delivery or currency and say nothing about
  who works there now;
- it is a single-notice lookup, not a bulk export. Callers choose the notice.

Source and procedure: https://www.gov.uk/government/publications/open-contracting
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitive_utils import parse_datetime, text_value
from pergamon.primitives import Organization, Primitive
from pergamon.providers.utils import as_list, as_object

BUYER_CONTACTS_CAPABILITY_ID = "notices.buyer_contacts"
BUYER_CONTACTS_HOSTS = ("www.contractsfinder.service.gov.uk",)
RELEASE_URL_TEMPLATE = (
    "https://www.contractsfinder.service.gov.uk/Published/Notice/releases/{notice_id}.json"
)
OPEN_CONTRACTING_POLICY_URL = "https://www.gov.uk/government/publications/open-contracting"
OGL_V3_URL_FRAGMENT = "open-government-licence/version/3"
OGL_V3_LICENSE = "Open Government Licence v3.0"
BUYER_ATTRIBUTION = "Contracts Finder (UK Cabinet Office), Open Contracting Data Standard release"
BUYER_ROLES = ("buyer", "procuringEntity")
NOT_FOUND_PATH = "/syserror/notfound"

_NOTICE_ID = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_EMAIL = re.compile(r"^[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)+$")
_EMAIL_MAX = 254

BUYER_CONTACTS_LIMITATIONS = (
    "Contact details are whatever the buyer typed on this one notice, as published on its "
    "publication date. They are not verified as deliverable or current, and say nothing "
    "about who works at the buyer today."
)


class BuyerContactsOptions(BaseModel):
    """The published notice id: the ``id`` GUID that ``notices.search`` returns per notice."""

    model_config = ConfigDict(extra="forbid", strict=True)

    notice_id: str = Field(
        description="Contracts Finder notice id (GUID), as returned in the search result `id`.",
        min_length=36,
        max_length=36,
    )

    @field_validator("notice_id")
    @classmethod
    def _guid(cls, value: str) -> str:
        if not _NOTICE_ID.match(value):
            raise ValueError("notice_id must be a Contracts Finder notice GUID")
        return value.lower()


def published_notice_id(value: str | None) -> str | None:
    return value.lower() if value and _NOTICE_ID.fullmatch(value) else None


class BuyerContact(BaseModel):
    """One buyer-role organisation on the notice and its published contact point."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    party_id: str
    organization_name: str
    roles: list[str]
    contact_name: str | None = None
    email: str | None = None
    email_domain: str | None = None
    telephone: str | None = None
    organization_website: str | None = None


class BuyerContactsRecord(BaseModel):
    """Typed contract of ``data`` for ``notices.buyer_contacts``."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    notice_id: str
    release_id: str
    ocid: str
    tender_id: str | None = None
    tender_title: str | None = None
    published_date: str | None = None
    notice_tags: list[str]
    status: Literal["contacts_published", "no_published_email"]
    buyer_party_ids: list[str]
    contacts: list[BuyerContact]
    skipped_invalid_email: int = Field(ge=0)
    release_url: str
    license_url: str | None = None
    publication_policy_url: str
    limitations: str


def _object_list(value: JsonValue | None, *, context: str) -> list[dict[str, JsonValue]]:
    if value is None:
        return []
    return [as_object(entry, context=context) for entry in as_list(value, context=context)]


def _reference_id(value: JsonValue | None, *, context: str) -> str | None:
    if value is None:
        return None
    return text_value(as_object(value, context=context).get("id"))


def _roles(party: dict[str, JsonValue]) -> list[str]:
    roles = party.get("roles")
    if roles is None:
        return []
    return [
        role
        for role in (text_value(entry) for entry in as_list(roles, context="OCDS party roles"))
        if role
    ]


def _valid_email(value: str | None) -> str | None:
    if value is None or len(value) > _EMAIL_MAX or not _EMAIL.match(value):
        return None
    return value


def _select_release(payload: dict[str, JsonValue], notice_id: str) -> dict[str, JsonValue]:
    """The release must be the one published under the requested notice id."""
    releases = _object_list(payload.get("releases"), context="OCDS releases")
    matching = [
        release
        for release in releases
        if (text_value(release.get("id")) or "").startswith(f"{notice_id}-")
    ]
    if len(matching) != 1:
        raise UpstreamError(
            f"Contracts Finder returned {len(matching)} releases bound to notice {notice_id}"
        )
    return matching[0]


async def lookup_buyer_contacts(
    http: HttpGateway,
    options: BuyerContactsOptions,
    *,
    provider_id: str = "contracts-finder",
) -> AdapterResult:
    """Read one OCDS release and return its buyer-role organisations and published mailboxes."""
    notice_id = options.notice_id
    release_url = RELEASE_URL_TEMPLATE.format(notice_id=notice_id)
    result = await http.get(
        release_url,
        allowed_hosts=BUYER_CONTACTS_HOSTS,
        headers={"Accept": "application/json"},
    )
    # An unknown id is not an HTTP 404: Contracts Finder redirects to an HTML error page.
    if result.url.endswith(NOT_FOUND_PATH):
        raise ResourceNotFound(f"No published Contracts Finder notice with id {notice_id}")
    ensure_success(result, provider=provider_id)
    payload = as_object(result.json(), context="Contracts Finder OCDS package")

    published_uri = text_value(payload.get("uri"))
    if published_uri is not None and published_uri != release_url:
        raise UpstreamError("Contracts Finder package uri does not match the requested notice")

    release = _select_release(payload, notice_id)
    release_id = text_value(release.get("id"))
    ocid = text_value(release.get("ocid"))
    if release_id is None or ocid is None:
        raise UpstreamError("Contracts Finder release is missing its id or ocid")

    tender = as_object(release.get("tender") or {}, context="OCDS tender")
    bound_ids = {
        party_id
        for party_id in (
            _reference_id(release.get("buyer"), context="OCDS buyer"),
            _reference_id(tender.get("procuringEntity"), context="OCDS procuringEntity"),
        )
        if party_id is not None
    }
    parties = _object_list(release.get("parties"), context="OCDS parties")
    if not bound_ids or not parties:
        raise UpstreamError(
            "Contracts Finder notice names no buyer or no parties, so it is not evidence "
            "that no contact was published"
        )

    contacts: list[BuyerContact] = []
    skipped = 0
    for party in parties:
        party_id = text_value(party.get("id"))
        roles = _roles(party)
        if (
            party_id is None
            or party_id not in bound_ids
            or not any(role in BUYER_ROLES for role in roles)
        ):
            continue
        name = text_value(party.get("name"))
        contact_point = party.get("contactPoint")
        cp_obj = (
            as_object(contact_point, context="OCDS contactPoint")
            if contact_point is not None
            else {}
        )
        raw_email = text_value(cp_obj.get("email"))
        contact_name = text_value(cp_obj.get("name"))
        telephone = text_value(cp_obj.get("telephone"))
        if name is None:
            continue
        email = _valid_email(raw_email)
        if raw_email is not None and email is None:
            skipped += 1
        if email is None and contact_name is None and telephone is None:
            continue
        details = party.get("details")
        website = (
            text_value(as_object(details, context="OCDS party details").get("url"))
            if details is not None
            else None
        )
        contacts.append(
            BuyerContact(
                party_id=party_id,
                organization_name=name,
                roles=roles,
                contact_name=contact_name,
                email=email,
                email_domain=email.rsplit("@", 1)[1].lower() if email else None,
                telephone=telephone,
                organization_website=website,
            )
        )

    license_url = text_value(payload.get("license"))
    record = BuyerContactsRecord(
        notice_id=notice_id,
        release_id=release_id,
        ocid=ocid,
        tender_id=text_value(tender.get("id")),
        tender_title=text_value(tender.get("title")),
        published_date=text_value(release.get("date")),
        notice_tags=[
            tag
            for tag in (
                text_value(entry)
                for entry in as_list(release.get("tag") or [], context="OCDS release tag")
            )
            if tag
        ],
        status="contacts_published" if contacts else "no_published_email",
        buyer_party_ids=sorted(bound_ids),
        contacts=contacts,
        skipped_invalid_email=skipped,
        release_url=release_url,
        license_url=license_url,
        publication_policy_url=text_value(payload.get("publicationPolicy"))
        or OPEN_CONTRACTING_POLICY_URL,
        limitations=BUYER_CONTACTS_LIMITATIONS,
    )

    published_at = parse_datetime(record.published_date)
    primitives: list[Primitive] = [
        Organization(
            id=f"{provider_id}:{notice_id}:{contact.party_id}",
            provider=provider_id,
            title=contact.organization_name,
            name=contact.organization_name,
            url=release_url,
            website=contact.organization_website,
            identifiers={"ocds_party_id": contact.party_id, "notice_id": notice_id},
            labels=contact.roles,
            published_at=published_at,
            attributes={
                k: v
                for k, v in (
                    ("contact_name", contact.contact_name),
                    ("contact_email", contact.email),
                    ("contact_email_domain", contact.email_domain),
                    ("contact_telephone", contact.telephone),
                    ("notice_ocid", ocid),
                    ("contact_scope", "published on this notice only; not verified or current"),
                )
                if v is not None
            },
        )
        for contact in contacts
    ]
    return AdapterResult(
        data=record.model_dump(mode="json"),
        source_urls=[result.url],
        upstream_status=result.status_code,
        primitives=primitives,
        license=OGL_V3_LICENSE
        if license_url and OGL_V3_URL_FRAGMENT in license_url
        else license_url,
        attribution=BUYER_ATTRIBUTION,
    )


BUYER_CONTACTS_CAPABILITY = CapabilityDescriptor(
    id=BUYER_CONTACTS_CAPABILITY_ID,
    summary=(
        "Published buyer contact point(s) (name, email, telephone) of one UK Contracts Finder "
        "notice, read from its OCDS release by exact notice id."
    ),
    input_model=BuyerContactsOptions,
)
