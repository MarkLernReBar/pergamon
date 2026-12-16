"""Directory records over real Research HTTP from recorded publisher fixtures.

Covers the free business directories (allbiz, bbb, yellowpages): compact search
facts, the exact verified profiles.get follow-up for every usable search card,
the profile-to-contacts chain, and the citation URLs retained for each source.
"""

from __future__ import annotations

from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.primitives import Organization, Person
from pergamon.providers.allbiz import AllBizAdapter
from pergamon.providers.directories import BBBAdapter, YellowPagesAdapter
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, _compact

FIXTURES = Path(__file__).resolve().parent / "providers"

SEARCH_CALLS = [
    {
        "provider": "allbiz",
        "capability": "businesses.search",
        "options": {"query": "Magnetic Ticket", "location": "Dallas, TX", "limit": 1},
    },
    {
        "provider": "bbb",
        "capability": "businesses.search",
        "options": {"query": "coffee", "location": "Austin, TX", "limit": 1},
    },
    {
        "provider": "yellowpages",
        "capability": "businesses.search",
        "options": {"query": "coffee", "location": "Austin, TX", "limit": 1},
    },
]

SEARCH_URLS = {
    "allbiz": "https://www.allbiz.com/search?ss=Magnetic+Ticket&searchcity=Dallas%2C+TX",
    "bbb": "https://www.bbb.org/search?find_country=USA&find_text=coffee&find_loc=Austin%2C+TX",
    "yellowpages": "https://www.yellowpages.com/search?search_terms=coffee"
    "&geo_location_terms=Austin%2C+TX",
}

PROFILE_URLS = {
    "allbiz": "https://www.allbiz.com/business/magnetic-ticket-label-corporation_1i-214-634-8600",
    "bbb": "https://www.bbb.org/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729",
    "yellowpages": "https://www.yellowpages.com/austin-tx/mip/summer-moon-coffee-south-1st-9992223",
}

PROFILE_PATHS = {
    "allbiz": "/business/magnetic-ticket-label-corporation_1i-214-634-8600",
    "bbb": "/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729",
    "yellowpages": "/austin-tx/mip/summer-moon-coffee-south-1st-9992223",
}


def _handler() -> httpx.MockTransport:
    """Serve the recorded publisher pages and refuse anything else."""

    def handle(request: httpx.Request) -> httpx.Response:
        host, path = request.url.host, request.url.path
        provider = {
            "www.allbiz.com": "allbiz",
            "www.bbb.org": "bbb",
            "www.yellowpages.com": "yellowpages",
        }.get(host)
        assert provider is not None, f"unexpected host {host}"
        if path == "/search":
            return httpx.Response(200, text=(FIXTURES / f"{provider}_search.html").read_text())
        assert path == PROFILE_PATHS[provider], f"unexpected profile path {path}"
        return httpx.Response(200, text=(FIXTURES / f"{provider}_profile.html").read_text())

    return httpx.MockTransport(handle)


def _directory_app(settings: Settings) -> FastAPI:
    return create_app(settings, http_transport=_handler(), resolve_dns=False)


def _search_and_follow(client: TestClient) -> tuple[dict, dict]:
    search = client.post("/v1/records", json={"calls": SEARCH_CALLS, "limit": 1}).json()
    detail_calls = [source["records"][0]["detail"] for source in search["sources"]]
    profile = client.post("/v1/records", json={"calls": detail_calls, "limit": 20}).json()
    return search, profile


def test_search_carry_facts_and_exact_verified_profile_details(settings) -> None:
    app = _directory_app(settings)
    with TestClient(app) as client:
        search, _ = _search_and_follow(client)
    assert search["status"] == "complete" and search["record_count"] == 3
    registry: ProviderRegistry = app.state.registry
    by_provider = {source["call"]["provider"]: source for source in search["sources"]}
    assert set(by_provider) == set(SEARCH_URLS)
    for provider, source in by_provider.items():
        assert source["status"] == "ok"
        assert source["provenance"]["source_urls"] == [SEARCH_URLS[provider]]
        record = source["records"][0]
        assert record["url"] == PROFILE_URLS[provider]
        detail = record["detail"]
        assert detail["provider"] == provider and detail["capability"] == "profiles.get"
        assert detail["options"] == {"url": PROFILE_URLS[provider]}
        options = registry.capability(provider, "profiles.get")[1].input_model
        assert (
            options.model_validate(detail["options"]).model_dump(mode="json") == detail["options"]
        )
        facts = record["facts"]
        assert facts["phone"] and facts["address"] and facts["rating"] is not None
    assert by_provider["allbiz"]["records"][0]["facts"]["distance"] == "8.5 km"
    assert by_provider["bbb"]["records"][0]["facts"]["accredited"] is True
    assert by_provider["bbb"]["records"][0]["facts"]["service_areas"] == ["USA"]
    assert (
        by_provider["yellowpages"]["records"][0]["facts"]["years_in_business"]
        == "24 Years in Business"
    )


def test_profile_details_keep_citations_and_named_contacts(settings) -> None:
    app = _directory_app(settings)
    with TestClient(app) as client:
        _, profile = _search_and_follow(client)
    assert profile["status"] == "complete"
    sources = {source["call"]["provider"]: source for source in profile["sources"]}
    assert set(sources) == set(PROFILE_URLS)

    allbiz = sources["allbiz"]
    assert allbiz["provenance"]["source_urls"] == [PROFILE_URLS["allbiz"]]
    org = allbiz["records"][0]
    assert org["kind"] == "organization" and org["url"] == PROFILE_URLS["allbiz"]
    facts = org["facts"]
    assert facts["employee_range"] == "100-250"
    assert facts["annual_sales_range"] == "$25,000,000 - 74,990,000"
    assert facts["founded"] == 1900
    assert facts["rating"] == 4.0 and facts["review_count"] == 13
    assert facts["phone"] == "(214) 634-8600"
    assert facts["phones"] == ["(214) 634-8600", "(615) 254-9471", "(615) 248-6816"]
    assert facts["fax"] == "(214) 634-1562"
    assert "sales@magticket.com" in facts["emails"]
    assert facts["is_verified"] is True and facts["active"] is True
    contacts = [record for record in allbiz["records"] if record["kind"] == "person"]
    assert len(contacts) > 1
    ceo = contacts[0]
    assert ceo["title"] == "Peter A. Pyhrr"
    assert ceo["facts"]["roles"] == ["CEO"]
    assert ceo["facts"]["affiliations"] == ["Magnetic Ticket & Label Corporation"]
    assert ceo["facts"]["position"] == "CEO"
    assert ceo["facts"]["emails"] == ["ppyhrr@magticket.com"]
    assert all(record["url"] == PROFILE_URLS["allbiz"] for record in allbiz["records"])

    bbb = sources["bbb"]
    assert bbb["provenance"]["source_urls"] == [PROFILE_URLS["bbb"]]
    facts = bbb["records"][0]["facts"]
    assert facts["rating"] == "A+" and facts["accredited"] is True
    assert facts["accreditation_status"] == "https://schema.org/CertificationActive"
    assert facts["accreditation_valid_from"] == "2025-03-10"
    assert facts["complaints_last_3_years"] == "894"
    assert facts["customer_reviews"] == "4792"
    assert facts["founding_date"] == "2020-05-01"
    assert facts["phone"] == "(617) 221-3852"
    assert facts["city"] == "Austin" and facts["state"] == "TX"
    assert facts["legal_name"] == "Ryze, Inc."
    principal = [record for record in bbb["records"] if record["kind"] == "person"]
    assert len(principal) == 1
    assert principal[0]["title"] == "Ms. Andrée Werner"
    assert principal[0]["facts"]["roles"] == ["Co-Founder"]
    assert principal[0]["facts"]["affiliations"] == ["Ryze, Inc."]
    assert all(record["url"] == PROFILE_URLS["bbb"] for record in bbb["records"])

    yellowpages = sources["yellowpages"]
    assert yellowpages["provenance"]["source_urls"] == [PROFILE_URLS["yellowpages"]]
    facts = yellowpages["records"][0]["facts"]
    assert facts["emails"] == ["south@summermooncoffee.com"]
    assert facts["phones"] == ["(512) 804-1665"]
    assert facts["rating"] == 5.0 and facts["review_count"] == 1
    assert facts["categories"] == [
        "Coffee Shops",
        "Coffee & Espresso Restaurants",
        "Restaurants",
    ]
    assert facts["hours"] == ["Mo-Fr 06:00-19:00", "Sa-Su 07:00-19:00"]
    assert yellowpages["records"][0]["url"] == PROFILE_URLS["yellowpages"]


def test_directory_records_stay_offline_bounded_without_next_calls(settings) -> None:
    app = _directory_app(settings)
    with TestClient(app) as client:
        search, profile = _search_and_follow(client)
    for evidence in (search, profile):
        assert evidence["status"] == "complete"
        for source in evidence["sources"]:
            assert not source.get("next_call")
            assert source["elapsed_ms"] is not None


def _directory_registry(settings: Settings) -> tuple[ProviderRegistry, HttpGateway]:
    http = HttpGateway(settings, transport=_handler(), resolve_dns=False)
    registry = ProviderRegistry([AllBizAdapter(http), BBBAdapter(http), YellowPagesAdapter(http)])
    return registry, http


async def test_unusable_search_urls_are_never_followed(settings) -> None:
    registry, http = _directory_registry(settings)
    try:
        unusable = [
            ("yellowpages", "https://www.yellowpages.com/austin-tx/mip/summer-moon?utm=x"),
            ("yellowpages", "http://www.yellowpages.com/austin-tx/mip/summer-moon"),
            ("bbb", "https://www.bbb.org/us/tx/austin/profile/ryze-inc"),
            (
                "bbb",
                "https://example.com/us/tx/austin/profile/coffee-and-tea/ryze-inc-0825-1000235729",
            ),
            ("allbiz", "https://www.allbiz.com/business/"),
            ("allbiz", "https://www.allbiz.com/business/magnetic-ticket-label-corp?ref=x"),
        ]
        for provider, url in unusable:
            card = Organization(
                id=f"{provider}:card", provider=provider, title="Card", name="Card", url=url
            )
            call = RecordCall(provider=provider, capability="businesses.search", options={})
            record = _compact(call, card, registry=registry)
            assert record.detail is None, url
        # A profile response never generates another profiles.get follow-up.
        profile_call = RecordCall(
            provider="allbiz", capability="profiles.get", options={"url": PROFILE_URLS["allbiz"]}
        )
        profile_record = _compact(
            profile_call,
            Organization(
                id="allbiz:profile",
                provider="allbiz",
                title="Magnetic Ticket & Label Corporation",
                name="Magnetic Ticket & Label Corporation",
                url=PROFILE_URLS["allbiz"],
            ),
            registry=registry,
        )
        assert profile_record.detail is None
    finally:
        await http.close()


async def test_directory_details_validate_against_registered_options(settings) -> None:
    registry, http = _directory_registry(settings)
    try:
        for provider, url in PROFILE_URLS.items():
            card = Organization(
                id=f"{provider}:card", provider=provider, title="Card", name="Card", url=url
            )
            call = RecordCall(provider=provider, capability="businesses.search", options={})
            record = _compact(call, card, registry=registry)
            assert record.detail is not None
            assert record.detail.provider == provider
            assert record.detail.capability == "profiles.get"
            assert record.detail.options == {"url": url}
    finally:
        await http.close()


def test_mailbox_limits_never_slice_an_address(settings) -> None:
    long_mailbox = "m" * 250 + "@magticket.example"
    assert len(long_mailbox) > 254
    contact = Person(
        id="allbiz:contact",
        provider="allbiz",
        title="Kim Leigh",
        name="Kim Leigh",
        url=PROFILE_URLS["allbiz"],
        roles=["Owner"],
        affiliations=["Magnetic Ticket & Label Corporation"],
        attributes={
            "position": "Owner",
            "emails": [
                "a@magticket.com",
                long_mailbox,
                "b@magticket.com",
                "c@magticket.com",
                "d@magticket.com",
                "e@magticket.com",
            ],
            "phones": ["(214) 634-8600"],
        },
    )
    record = _compact(RecordCall(provider="allbiz", capability="profiles.get", options={}), contact)
    assert record.facts["emails"] == [
        "a@magticket.com",
        "b@magticket.com",
        "c@magticket.com",
        "d@magticket.com",
        "e@magticket.com",
    ]
    assert "emails" in record.shortened
    assert all("…" not in mailbox for mailbox in record.facts["emails"])
    assert all(len(mailbox) <= 254 for mailbox in record.facts["emails"])
    assert record.facts["roles"] == ["Owner"]
    assert record.facts["affiliations"] == ["Magnetic Ticket & Label Corporation"]

    principal = Person(
        id="bbb:principal",
        provider="bbb",
        title="Ann Owner",
        name="Ann Owner",
        url=PROFILE_URLS["bbb"],
        attributes={"position": "Owner", "email": long_mailbox},
    )
    record = _compact(RecordCall(provider="bbb", capability="profiles.get", options={}), principal)
    assert "email" not in record.facts and "email" in record.shortened
    kept = Person(
        id="bbb:kept",
        provider="bbb",
        title="Ann Owner",
        name="Ann Owner",
        url=PROFILE_URLS["bbb"],
        attributes={"position": "Owner", "email": "ann@ryze.example"},
    )
    record = _compact(RecordCall(provider="bbb", capability="profiles.get", options={}), kept)
    assert record.facts["email"] == "ann@ryze.example"
