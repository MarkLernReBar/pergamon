from __future__ import annotations

import copy

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers.domain_registration import ALLOWED_HOSTS, build_adapters

RDAP = {"content-type": "application/rdap+json"}


def record(domain="acme.com", **over):
    url = f"https://rdap.verisign.com/{domain.rpartition('.')[2]}/v1/domain/{domain}"
    abuse = [
        ["version", {}, "text", "4.0"],
        ["fn", {}, "text", ""],
        ["tel", {"type": "voice"}, "uri", "tel:+1.5550100"],
        ["email", {}, "text", "abuse@registrar.example.org"],
    ]
    return {
        "objectClassName": "domain",
        "handle": "1234_DOMAIN_COM-VRSN",
        "ldhName": domain.upper(),
        "links": [
            {"value": url, "rel": "self", "href": url},
            {"value": url, "rel": "related", "href": f"https://rdap.example.org/{domain}"},
        ],
        "status": ["client transfer prohibited", "server hold", "brand new code"],
        "entities": [
            {
                "objectClassName": "entity",
                "handle": "9999",
                "roles": ["registrar"],
                "links": [{"href": "http://registrar.example.org", "rel": "about"}],
                "publicIds": [{"type": "IANA Registrar ID", "identifier": "9999"}],
                "vcardArray": ["vcard", [["fn", {}, "text", "Example Registrar, Inc."]]],
                "entities": [
                    {
                        "objectClassName": "entity",
                        "roles": ["abuse"],
                        "vcardArray": ["vcard", abuse],
                    }
                ],
            }
        ],
        "events": [
            {"eventAction": "registration", "eventDate": "2020-06-15T04:00:00Z"},
            {"eventAction": "expiration", "eventDate": "2027-06-15T04:00:00Z"},
            {"eventAction": "last changed", "eventDate": "2024-01-02T03:04:05Z"},
            {"eventAction": "last update of RDAP database", "eventDate": "2026-06-14T23:00:00Z"},
        ],
        "secureDNS": {"delegationSigned": True, "dsData": [{"keyTag": 7, "digest": "AB"}]},
        "nameservers": [{"objectClassName": "nameserver", "ldhName": "NS1.EXAMPLE.ORG"}],
    } | over


@pytest.fixture
def ask(settings: Settings):
    async def run(domain, reply=None, seen=None):
        def handler(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(request)
            if callable(reply):
                return reply(request)
            name = request.url.path.rpartition("/")[2]
            return httpx.Response(200, json=reply or record(name), headers=RDAP)

        http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        [adapter] = build_adapters(settings, http)
        try:
            return await call_adapter(adapter, "domains.get", {"domain": domain})
        finally:
            await http.close()

    return run


async def test_full_row(ask) -> None:
    seen: list[httpx.Request] = []
    result = await ask("acme.com", seen=seen)
    url = "https://rdap.verisign.com/com/v1/domain/acme.com"
    assert [(r.method, str(r.url), r.headers["accept"]) for r in seen] == [
        ("GET", url, "application/rdap+json")
    ]
    row = {
        "domain": "acme.com",
        "unicode_name": None,
        "created_at": "2020-06-15T04:00:00Z",
        "updated_at": "2024-01-02T03:04:05Z",
        "expires_at": "2027-06-15T04:00:00Z",
        "age_years": 5,
        "age_days": 2190,
        "registrar": {
            "name": "Example Registrar, Inc.",
            "iana_id": "9999",
            "website": "http://registrar.example.org",
        },
        "abuse_contact": {
            "label": "The registrar's desk for reporting misuse. Not a contact at the company.",
            "phones": ["+1.5550100"],
            "emails": ["abuse@registrar.example.org"],
        },
        "name_servers": ["ns1.example.org"],
        "statuses": [
            {
                "status": "client transfer prohibited",
                "meaning": "The registrar blocks moves to another registrar. "
                "This is a common safety lock.",
            },
            {
                "status": "server hold",
                "meaning": "The registry switched the name off, so a website or email cannot work.",
            },
            {"status": "brand new code", "meaning": None},
        ],
        "dnssec": {"signed": True, "ds_records": [{"keyTag": 7, "digest": "AB"}]},
        "events": [{"event": e["eventAction"], "at": e["eventDate"]} for e in record()["events"]],
        "registry_id": "1234_DOMAIN_COM-VRSN",
        "registry_record_url": url,
        "registrar_record_url": "https://rdap.example.org/acme.com",
    }
    data = dict(result.data)
    assert data.pop("domains") == [row]
    note, checked_at = data.pop("note"), data.pop("checked_at")
    assert data == {
        "count": 1,
        "total": 1,
        "searched_domain": "acme.com",
        "registered": True,
        "as_of": "2026-06-14T23:00:00Z",
    }
    assert "not of the company" in note and "does not prove who holds" in note
    assert "adds a year when the expiry date passes" in note
    assert "as a whole" not in note and "look like another name" not in note
    assert checked_at.endswith("+00:00")
    assert result.source_urls == [url]
    assert result.cache_ttl_seconds == 3_600
    assert (result.page.total, result.page.next_cursor) == (1, None)
    [item] = result.primitives
    assert (item.kind, item.entity_type, item.id) == (
        "entity",
        "domain",
        "domain-registration:acme.com",
    )
    assert item.identifiers == {
        "domain": "acme.com",
        "registry_id": "1234_DOMAIN_COM-VRSN",
        "registrar_iana_id": "9999",
    }
    assert item.attributes == row
    assert item.updated_at.isoformat() == "2024-01-02T03:04:05+00:00"


@pytest.mark.parametrize(
    ("created", "now", "years", "days"),
    [
        ("2020-06-15T04:00:00Z", "2026-06-15T04:00:00Z", 6, 2191),
        ("2020-06-15T23:00:00Z", "2021-06-15T01:00:00Z", 1, 365),
        ("2020-06-15T23:00:00Z", "2021-06-14T23:30:00Z", 0, 364),
        ("2020-06-15T23:00:00-04:00", "2021-06-15T12:00:00Z", 0, 364),
        ("2021-06-15T01:00:00Z", "2021-06-15T09:00:00Z", 0, 0),
    ],
)
async def test_age_turns_on_the_anniversary(ask, created, now, years, days) -> None:
    reply = record()
    reply["events"][0]["eventDate"], reply["events"][3]["eventDate"] = created, now
    row = (await ask("acme.com", reply)).data["domains"][0]
    assert (row["age_years"], row["age_days"]) == (years, days)


async def test_status_meanings(ask) -> None:
    says = {
        "active": "no locks",
        "inactive": "no name servers",
        "client hold": "The registrar switched the name off",
        "redemption period": "The holder can still get it back",
        "pending restore": "asked to get a deleted name back",
        # The registry sends this one beside "redemption period", so both must be true together.
        "pending delete": "will release it unless the holder gets it back first",
        "auto renew period": "the registry renewed the name by itself",
    }
    result = await ask("acme.com", record(status=list(says)))
    meanings = {s["status"]: s["meaning"] for s in result.data["domains"][0]["statuses"]}
    assert list(meanings) == list(says)
    for status, words in says.items():
        assert words in meanings[status]


async def test_name_with_a_final_dot_is_the_same_name(ask) -> None:
    result = await ask("acme.com", record(ldhName="ACME.COM."))
    assert result.data["domains"][0]["domain"] == "acme.com"


async def test_blank_fields_stay_blank(ask) -> None:
    reply = record(handle=None, links=[], secureDNS={"delegationSigned": False})
    del reply["nameservers"]
    del reply["events"][2]
    registrar = reply["entities"][0]
    del registrar["links"], registrar["publicIds"]
    for entry in registrar["entities"][0]["vcardArray"][1]:
        entry[3] = ""
    result = await ask("acme.com", reply)
    row = result.data["domains"][0]
    assert row["registrar"] == {
        "name": "Example Registrar, Inc.",
        "iana_id": None,
        "website": None,
    }
    assert row["abuse_contact"]["phones"] == row["abuse_contact"]["emails"] == []
    assert row["name_servers"] == row["dnssec"]["ds_records"] == []
    assert row["dnssec"]["signed"] is False
    assert row["updated_at"] is row["registry_id"] is row["registrar_record_url"] is None
    assert result.primitives[0].identifiers == {"domain": "acme.com"}
    assert result.primitives[0].updated_at is None


# What a person pastes, the name to look up, and whether they named more than the domain.
PLAIN = [
    "acme.com",
    "ACME.COM",
    "Acme.Com",
    "  acme.com  ",
    "acme.com.",
    "acme.com,",
    "acme.com/",
    "acme.com!",
    "acme.com?",
    "(acme.com)",
    "<acme.com>",
    '"acme.com"',
    "'acme.com'",
    "“acme.com”",
    "www.acme.com",
    "WWW.ACME.COM",
    "www.acme.com/",
    "http://acme.com",
    "https://acme.com",
    "https://acme.com/",
    "https://www.acme.com",
    "https://www.acme.com/",
    "HTTPS://WWW.ACME.COM/",
    "http:/acme.com",
    "//acme.com",
    "ftp://acme.com",
    "acme.com:443",
    "https://acme.com:8443/",
    "<https://acme.com>",
    "acme.com Inc",
    "acme.com, Inc.",
    "Acme Inc. acme.com",
    "The Acme Company acme.com",
    "Smith & Sons, acme.com",
    "O'Brien's acme.com",
    "acme.com TX",
    "acme.com, Texas",
    "acme.com Houston, TX 77002",
    "U.S. Acme acme.com",
    "when was acme.com registered?",
    "acme.com https://www.acme.com/",
    "acme。com",
    "ａｃｍｅ.com",
    "acme\u200b.com",
    "*.acme.com",
    "`acme.com`",
    "**acme.com**",
    "|acme.com|",
    "«acme.com»",
    "(see acme.com).",
    "acme.com…",
    "acme.com，",  # noqa: RUF001
    "acme.com？",  # noqa: RUF001
    "acme.com's",
    "acme.com’s.",  # noqa: RUF001
    "[Acme](https://acme.com)",
    "[acme.com](https://acme.com)",
    "[our site](https://www.acme.com/).",
    "https:acme.com",
    "site:acme.com",
    "Website:https://www.acme.com",
    "https%3A%2F%2Fwww.acme.com",
    "acme.com,www.acme.com",
    "Acme,acme.com",
    "acme.com,Inc.",
]
LONGER = [
    "https://acme.com/about",
    "acme.com/pricing?plan=pro#top",
    "https://acme.com/?utm_source=mail",
    "https://acme.com?ref=beta.net",
    "https://acme.com/login?next=https://beta.net/x",
    "https://acme.com/#team",
    "https://user:pass@acme.com/",
    "acme.com\\about",
    "shop.acme.com",
    "https://www.shop.acme.com",
    "blog.eu.acme.com/post",
    "_dmarc.acme.com",
    "mail.acme.com:25",
    "jane@acme.com",
    "mailto:jane@acme.com",
    "Jane Doe <jane@acme.com>",
    "beta.net@acme.com",
    "acme.com.evil.acme.com",
    "acme.com shop.acme.com",
    "shop.acme.com acme.com",
    "shop.acme.com,acme.com",
    "https%3A%2F%2Fwww.acme.com%2Fjobs",
    "https://acme.com:/about",
    "https://acme.com/news/a,123.html",
    "https://acme.com/shop;page=index.html",
    "https://acme.com/map/@29.7,-95.3,15z",
    "https://us,er:pa;ss@acme.com/",
    "bücher.acme.com",
    "हिन्दी.acme.com",
]
NAMES = [
    ("3m.com", "3m.com"),
    ("7-eleven.com", "7-eleven.com"),
    ("a.com", "a.com"),
    ("www.com", "www.com"),
    ("com.com", "com.com"),
    ("speedtest.net", "speedtest.net"),
    ("https://www.behance.net/", "behance.net"),
    ("münchen.com", "xn--mnchen-3ya.com"),
    ("MÜNCHEN.com", "xn--mnchen-3ya.com"),
    ("mu\u0308nchen.com", "xn--mnchen-3ya.com"),
    ("https://www.straße.com/", "xn--strae-oqa.com"),
    ("xn--mnchen-3ya.com", "xn--mnchen-3ya.com"),
    ("XN--MNCHEN-3YA.COM", "xn--mnchen-3ya.com"),
    ("日本語.com", "xn--wgv71a119e.com"),
    ("☃.net", "xn--n3h.net"),
    ("https://www.☃.net/", "xn--n3h.net"),
    ("❤.com", "xn--qei.com"),
    ("❤\ufe0f.com", "xn--qei.com"),
    ("I❤.com", "xn--i-7iq.com"),
]


@pytest.mark.parametrize(
    ("text", "domain", "more"),
    [(text, "acme.com", False) for text in PLAIN]
    + [(text, "acme.com", True) for text in LONGER]
    + [(text, domain, False) for text, domain in NAMES],
)
async def test_pasted_address_becomes_the_registered_name(ask, text, domain, more) -> None:
    seen: list[httpx.Request] = []
    result = await ask(text, seen=seen)
    ending = domain.rpartition(".")[2]
    assert [str(r.url) for r in seen] == [f"https://rdap.verisign.com/{ending}/v1/domain/{domain}"]
    assert result.data["searched_domain"] == domain
    assert (f"This lookup is for {domain} as a whole" in result.data["note"]) is more
    assert "jane" not in result.model_dump_json().lower()


@pytest.mark.parametrize(
    "text",
    [
        "Acme",
        "Acme Inc",
        "The Acme Company",
        "Acme, Inc.",
        "St. Louis Plumbing",
        "U.S. Steel",
        "acme . com",
        "acme,com",
        ".com",
        "com",
        "http://",
        "https://localhost/acme.com",
        "192.168.1.1",
        "https//acme.com",
        "555-555-0100",
        "...",
    ],
)
async def test_company_name_is_never_turned_into_an_address(ask, text) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(InvalidOptions, match="Give a web address such as acme.com"):
        await ask(text, seen=seen)
    assert seen == []


@pytest.mark.parametrize(
    "text",
    [
        "acme.org",
        "acme.co.uk",
        "acme.com.au",
        "acme.io",
        "https://acme.ai/x.com",
        "acme.com.evil.org",
        "jane@acme.org",
        "acme.cmo",
        "acme.рф",
        "acme.xn--p1ai",
        "J.Crew",
    ],
)
async def test_other_endings_name_the_ones_covered(ask, text) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(InvalidOptions, match=r"ending in \.com and \.net only"):
        await ask(text, seen=seen)
    assert seen == []


@pytest.mark.parametrize(
    "text",
    [
        "acme.com beta.com",
        "acme.com or acme.net",
        "J.Crew jcrew.com",
        "acme.com beta.org",
        "acme.com,beta.com",
        "acme.com,www.beta.com",
        "acme.com;www.beta.com",
        "www.acme.com|www.beta.com",
        "www.acme.com、www.beta.com",
        "www.acme.com，www.beta.com",  # noqa: RUF001
        "jane@acme.com,joe@beta.com",
        "jane@acme.com;joe@beta.com",
        "jane@acme.com,joe@beta.org",
        "mailto:jane@acme.com,joe@beta.com",
        "<jane@acme.com>,<joe@beta.com>",
        "https://www.acme.com/,https://www.beta.com/",
        "https://www.acme.com/,beta.org",
        "https://acme.com/about,https://beta.org/about",
        "acme.com/about,www.beta.org/about",
        "acme.com/about,beta.com/about",
        "[acme.com](https://beta.com)",
    ],
)
async def test_two_addresses_are_refused(ask, text) -> None:
    with pytest.raises(InvalidOptions, match="one web address at a time"):
        await ask(text)


@pytest.mark.parametrize(
    "text",
    [
        "acme..com",
        "-acme.com",
        "acme-.com",
        "foo_bar.com",
        "o'brien.com",
        "smith&sons.com",
        "acme%2ecom.com",
        "a" * 64 + ".com",
        "o’brien.com",  # noqa: RUF001
        "acme–inc.com",  # noqa: RUF001
        "❤" * 60 + ".com",
        # Two addresses joined by a stray mark.
        "www.acme.com&www.beta.com",
        "www.acme.com+www.beta.com",
        "www.acme.com:www.beta.com",
        "www.acme.com→www.beta.com",
        "www.acme.com–www.beta.com",  # noqa: RUF001
        "www.acme.com...www.beta.com",
    ],
)
async def test_impossible_names_are_errors_not_unregistered(ask, text) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(InvalidOptions, match="not a valid web address"):
        await ask(text, seen=seen)
    assert seen == []


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"domain": ""},
        {"domain": "   "},
        {"domain": None},
        {"domain": ["acme.com"]},
        {"domain": "a" * 2_001},
        {"domain": "acme.com", "host": "evil.example.org"},
    ],
)
async def test_invalid_options(settings: Settings, options) -> None:
    http = HttpGateway(settings, resolve_dns=False)
    with pytest.raises(ValidationError):
        await call_adapter(build_adapters(settings, http)[0], "domains.get", options)
    await http.close()


async def test_not_registered_is_an_answer(ask) -> None:
    result = await ask(
        "https://www.no-such-acme.com/shop",
        lambda r: httpx.Response(404, content=b"", headers=RDAP),
    )
    data = result.data
    assert (data["domains"], data["count"], data["total"]) == ([], 0, 0)
    assert (data["registered"], data["as_of"]) == (False, None)
    assert data["note"].startswith("no-such-acme.com is not registered.")
    assert "as a whole" not in data["note"]
    assert result.upstream_status == 404
    assert "does not prove that a company does not exist" in data["note"]
    assert data["checked_at"]
    assert result.primitives == []
    assert (result.page.total, result.page.next_cursor) == (0, None)
    assert result.source_urls == ["https://rdap.verisign.com/com/v1/domain/no-such-acme.com"]


async def test_404_from_something_else_is_not_an_answer(ask) -> None:
    page = httpx.Response(404, text="Not found", headers={"content-type": "text/html"})
    with pytest.raises(UpstreamError, match="404"):
        await ask("acme.com", lambda r: page)


@pytest.mark.parametrize("status", [400, 403, 410, 500])
async def test_upstream_error(ask, monkeypatch, status) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", staticmethod(lambda attempt: 0.0))
    with pytest.raises(UpstreamError, match=str(status)):
        await ask("acme.com", lambda r: httpx.Response(status, headers=RDAP))


async def test_rate_limit_is_reported(ask) -> None:
    with pytest.raises(UpstreamRateLimited):
        await ask("acme.com", lambda r: httpx.Response(429, headers={"retry-after": "90"}))


async def test_cut_off_reply(ask) -> None:
    with pytest.raises(UpstreamError, match="invalid JSON"):
        await ask("acme.com", lambda r: httpx.Response(200, text='{"ldhName":', headers=RDAP))


async def test_redirect_to_another_host_is_refused(ask) -> None:
    away = {"location": "https://rdap.example.org/domain/acme.com"}
    with pytest.raises(Exception, match="not allow-listed"):
        await ask("acme.com", lambda r: httpx.Response(302, headers=away))
    assert ALLOWED_HOSTS == ("rdap.verisign.com",)


@pytest.mark.parametrize("key", ["ldhName", "events", "entities", "secureDNS", "status"])
async def test_missing_field_is_named(ask, key) -> None:
    reply = record()
    del reply[key]
    with pytest.raises(UpstreamError, match=f"left out {key}"):
        await ask("acme.com", reply)


@pytest.mark.parametrize("index", [0, 1, 3])
async def test_missing_date_is_named(ask, index) -> None:
    reply = record()
    action = reply["events"].pop(index)["eventAction"]
    with pytest.raises(UpstreamError, match=f"left out the {action} date"):
        await ask("acme.com", reply)


async def test_missing_registrar_unreadable_date_and_wrong_name(ask) -> None:
    with pytest.raises(UpstreamError, match="left out the registrar"):
        await ask("acme.com", record(entities=[]))
    reply = copy.deepcopy(record())
    reply["events"][0]["eventDate"] = "soon"
    with pytest.raises(UpstreamError, match="unreadable registration date"):
        await ask("acme.com", reply)
    with pytest.raises(UpstreamError, match=r"other than acme\.com"):
        await ask("acme.com", record("beta.com"))


async def test_international_name_is_shown_both_ways(ask) -> None:
    result = await ask("xn--80ak6aa92e.com")
    row = result.data["domains"][0]
    assert row["domain"] == "xn--80ak6aa92e.com"
    assert row["unicode_name"] == "аррӏе.com"  # noqa: RUF001
    assert "look like another name" in result.data["note"]


@pytest.mark.parametrize(
    ("domain", "shown"),
    [
        ("xn--n3h.net", "☃.net"),  # Symbols break today's rules but such names exist.
        ("xn--i-7iq.com", "i❤.com"),
        ("xn--0.com", None),
        ("xn--a.com", None),
        ("xn--99999999.com", None),
        ("xn--dca.com", None),  # A capital É, which no valid name holds.
        ("xn--kalw1c.com", None),  # A symbol among hidden control characters.
    ],
)
async def test_coded_name_is_decoded_when_it_can_be(ask, domain, shown) -> None:
    assert (await ask(domain)).data["domains"][0]["unicode_name"] == shown


def test_descriptor_states_the_terms(settings: Settings) -> None:
    [adapter] = build_adapters(settings, HttpGateway(settings, resolve_dns=False))
    assert "verisign.com" in adapter.descriptor.license
    assert "in bulk" in adapter.descriptor.description
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
