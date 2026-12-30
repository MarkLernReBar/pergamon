from __future__ import annotations

import copy

import httpx
import pytest
from pydantic import JsonValue, ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers.buyer_contacts import (
    BUYER_CONTACTS_CAPABILITY,
    BuyerContactsOptions,
    BuyerContactsRecord,
    lookup_buyer_contacts,
)

NOTICE_ID = "11111111-2222-4333-8444-555555555555"
RELEASE_URL = (
    f"https://www.contractsfinder.service.gov.uk/Published/Notice/releases/{NOTICE_ID}.json"
)


def _package() -> dict[str, JsonValue]:
    return {
        "uri": RELEASE_URL,
        "publishedDate": "2026-01-02T10:00:00+00:00",
        "license": "http://www.nationalarchives.gov.uk/doc/open-government-licence/version/3/",
        "publicationPolicy": "https://www.gov.uk/government/publications/open-contracting",
        "releases": [
            {
                "ocid": "ocds-b5fd17-example",
                "id": f"{NOTICE_ID}-100001",
                "date": "2026-01-02T10:00:00+00:00",
                "tag": ["award"],
                "buyer": {"id": "GB-CFS-1", "name": "Example Borough Council"},
                "tender": {"id": "EXB001-DN1-2", "title": "Example waste collection"},
                "parties": [
                    {
                        "id": "GB-CFS-1",
                        "name": "Example Borough Council",
                        "contactPoint": {
                            "name": "Procurement Team",
                            "email": "procurement@council.example",
                            "telephone": "+44 0000 000000",
                        },
                        "details": {"url": "https://council.example/"},
                        "roles": ["buyer"],
                    },
                    {
                        "id": "GB-COH-9",
                        "name": "Example Supplier Ltd",
                        "contactPoint": {"email": "sales@supplier.example"},
                        "roles": ["supplier"],
                    },
                ],
            }
        ],
    }


def _gateway(settings, body: dict[str, JsonValue] | None = None, *, seen=None) -> HttpGateway:
    payload = body if body is not None else _package()

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        return httpx.Response(200, json=payload)

    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


async def _lookup(http: HttpGateway, notice_id: str = NOTICE_ID):
    try:
        return await lookup_buyer_contacts(http, BuyerContactsOptions(notice_id=notice_id))
    finally:
        await http.close()


async def test_returns_buyer_mailbox_bound_to_notice(settings) -> None:
    seen: list[httpx.Request] = []
    result = await _lookup(_gateway(settings, seen=seen))

    assert len(seen) == 1
    assert seen[0].method == "GET"
    assert str(seen[0].url) == RELEASE_URL

    record = BuyerContactsRecord.model_validate(result.data)
    assert record.status == "contacts_published"
    assert record.notice_id == NOTICE_ID
    assert record.release_id == f"{NOTICE_ID}-100001"
    assert record.tender_id == "EXB001-DN1-2"
    assert record.buyer_party_ids == ["GB-CFS-1"]
    [contact] = record.contacts
    assert contact.email == "procurement@council.example"
    assert contact.email_domain == "council.example"
    assert contact.organization_name == "Example Borough Council"
    assert contact.roles == ["buyer"]
    assert contact.organization_website == "https://council.example/"
    # the supplier's mailbox is on the release but is not a buyer-role contact
    assert "supplier.example" not in str(result.data)


async def test_contact_name_and_telephone_are_returned(settings) -> None:
    result = await _lookup(_gateway(settings))

    record = BuyerContactsRecord.model_validate(result.data)
    [contact] = record.contacts
    assert contact.contact_name == "Procurement Team"
    assert contact.telephone == "+44 0000 000000"
    [organization] = result.primitives
    assert organization.attributes["contact_name"] == "Procurement Team"
    assert organization.attributes["contact_telephone"] == "+44 0000 000000"


async def test_result_carries_license_sources_and_primitive(settings) -> None:
    result = await _lookup(_gateway(settings))

    assert result.license == "Open Government Licence v3.0"
    assert result.source_urls == [RELEASE_URL]
    assert result.data["publication_policy_url"] == (
        "https://www.gov.uk/government/publications/open-contracting"
    )
    assert result.attribution is not None and "Contracts Finder" in result.attribution
    [organization] = result.primitives
    assert organization.kind == "organization"
    assert organization.identifiers == {"ocds_party_id": "GB-CFS-1", "notice_id": NOTICE_ID}
    assert organization.attributes["contact_email"] == "procurement@council.example"


async def test_procuring_entity_role_is_reported(settings) -> None:
    package = _package()
    release = copy.deepcopy(package["releases"][0])  # type: ignore[index]
    release["tender"]["procuringEntity"] = {"id": "GB-CFS-2", "name": "Example Agency"}
    release["parties"].append(
        {
            "id": "GB-CFS-2",
            "name": "Example Agency",
            "contactPoint": {"email": "tenders@agency.example"},
            "roles": ["procuringEntity"],
        }
    )
    package["releases"] = [release]

    result = await _lookup(_gateway(settings, package))

    record = BuyerContactsRecord.model_validate(result.data)
    assert [c.party_id for c in record.contacts] == ["GB-CFS-1", "GB-CFS-2"]
    assert record.contacts[1].roles == ["procuringEntity"]


async def test_buyer_without_published_contact_is_an_honest_empty_result(settings) -> None:
    package = _package()
    party = package["releases"][0]["parties"][0]  # type: ignore[index]
    party["contactPoint"] = {}

    result = await _lookup(_gateway(settings, package))

    record = BuyerContactsRecord.model_validate(result.data)
    assert record.status == "no_published_email"
    assert record.contacts == []
    assert record.buyer_party_ids == ["GB-CFS-1"]
    assert result.primitives == []


async def test_malformed_email_is_skipped_and_counted(settings) -> None:
    package = _package()
    party = package["releases"][0]["parties"][0]  # type: ignore[index]
    party["contactPoint"] = {"email": "not an address"}

    result = await _lookup(_gateway(settings, package))

    record = BuyerContactsRecord.model_validate(result.data)
    assert record.status == "no_published_email"
    assert record.skipped_invalid_email == 1


async def test_party_not_bound_to_buyer_is_ignored_even_with_buyer_role(settings) -> None:
    package = _package()
    package["releases"][0]["buyer"] = {"id": "GB-CFS-OTHER"}  # type: ignore[index]

    result = await _lookup(_gateway(settings, package))

    record = BuyerContactsRecord.model_validate(result.data)
    assert record.contacts == []
    assert record.buyer_party_ids == ["GB-CFS-OTHER"]


async def test_release_for_a_different_notice_is_rejected(settings) -> None:
    package = _package()
    package["releases"][0]["id"] = "99999999-2222-4333-8444-555555555555-1"  # type: ignore[index]

    with pytest.raises(UpstreamError, match="bound to notice"):
        await _lookup(_gateway(settings, package))


async def test_package_uri_mismatch_is_rejected(settings) -> None:
    package = _package()
    package["uri"] = RELEASE_URL.replace(NOTICE_ID, "99999999-2222-4333-8444-555555555555")

    with pytest.raises(UpstreamError, match="does not match"):
        await _lookup(_gateway(settings, package))


async def test_unknown_notice_redirect_is_not_found(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/Published/"):
            return httpx.Response(
                302,
                headers={
                    "Location": "https://www.contractsfinder.service.gov.uk/syserror/notfound"
                },
            )
        return httpx.Response(200, text="<html>Not found</html>")

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    with pytest.raises(ResourceNotFound):
        await _lookup(http)


async def test_upstream_rejection_is_reported(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(403)),
        resolve_dns=False,
    )
    with pytest.raises(UpstreamRejected):
        await _lookup(http)


async def test_non_json_body_is_an_upstream_error(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(200, text="<html></html>")),
        resolve_dns=False,
    )
    with pytest.raises(UpstreamError):
        await _lookup(http)


@pytest.mark.parametrize(
    "bad",
    [
        "",
        "not-a-guid",
        "../../etc/passwd",
        "https://evil.example/x",
        f"{NOTICE_ID}?x=1",
        "1111111122224333844455555555555z",
    ],
)
def test_notice_id_must_be_a_guid(bad: str) -> None:
    with pytest.raises(ValidationError):
        BuyerContactsOptions(notice_id=bad)


def test_notice_id_is_exact_and_normalised() -> None:
    assert BuyerContactsOptions(notice_id=NOTICE_ID.upper()).notice_id == NOTICE_ID
    with pytest.raises(ValidationError):
        BuyerContactsOptions.model_validate({"notice_id": NOTICE_ID, "url": "https://x.example"})


def test_capability_descriptor_exposes_the_input_schema() -> None:
    assert BUYER_CONTACTS_CAPABILITY.id == "notices.buyer_contacts"
    schema = BUYER_CONTACTS_CAPABILITY.as_schema()["input_schema"]
    assert schema["required"] == ["notice_id"]  # type: ignore[index]


@pytest.mark.parametrize("missing", ["parties", "buyer"])
async def test_notice_without_parties_or_buyer_is_not_an_empty_answer(settings, missing) -> None:
    package = _package()
    del package["releases"][0][missing]  # type: ignore[index]

    with pytest.raises(UpstreamError, match="not evidence"):
        await _lookup(_gateway(settings, package))
