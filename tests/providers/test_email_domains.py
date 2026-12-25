from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import email_domains

CLASSIFY = "domains.classify"

SUFFIXES = """// This Source Code Form is subject to the terms of the Mozilla Public License
// ===BEGIN ICANN DOMAINS===

// com : https://www.verisign.com/
com
net
org
edu
gov
io
de

// ac : http://nic.ac/rules.htm
ac
com.ac

uk
ac.uk
co.uk
gov.uk
au
com.au
br
com.br
gov.br
ac.gov.br
us
tx.us
k12.tx.us
cc.tx.us
ma.us
pl
edu.pl
mil.pl
gr
edu.gr
in
nic.in
scot
je
tr
bel.tr
la
jp
co.jp
go.jp
lg.jp
*.kobe.jp
!city.kobe.jp
*.ck
!www.ck
cn
公司.cn
nz
co.nz
school.nz
// ===END ICANN DOMAINS===
// ===BEGIN PRIVATE DOMAINS===

// GitHub, Inc.
// Submitted by Sam Sample <sam@example.org>
github.io

// Shopify : https://www.example.org
// Submitted by Pat Sample <pat@example.org>
myshopify.com

// Amazon EC2
// Submitted by Example <psl@example.org>
*.compute.amazonaws.com

// iki.fi
iki.fi

// CentralNic : https://www.example.org
uk.com

// .de domains (grandfathered)
old-names.de

// Scottish Sample Office : https://www.example.org
// Submitted by Example <psl@example.org>
gov.scot

// EU.org : https://eu.org/
// Submitted by Example <psl@example.org>
edu.eu.org

// Example University : https://www.example.org
uni-sample.de
// ===END PRIVATE DOMAINS===
"""

SERVICES: dict[str, Any] = {
    "gmail.com": {
        "costs": "free",
        "hosted": "US",
        "cloud": "Google Cloud",
        "hosts": ["gmail.com", "googlemail.com"],
        "jurisdiction": "US",
        "mx_hosts": ["mx1.example.org"],
        "remark": "Made-up remark.",
        "signup_verification": ["mobile"],
        "type": "mailbox",
    },
    "yahoo": {
        "costs": "free",
        "hosts": ["yahoo.com", "yahoo.co.uk", "yahoo.com.br"],
        "old_hosts": ["oldyahoo.net", "yahoo.com"],
        "type": "mailbox",
    },
    "closed.net": {
        "costs": "free",
        "hosts": ["closed.net"],
        "discontinued": True,
        "type": "mailbox",
    },
    "hey.com": {"costs": "paid", "hosts": ["hey.com"], "type": "mailbox"},
    "nocost.net": {"hosts": ["nocost.net"], "type": "mailbox"},
    "comcast.net": {"costs": "paid", "hosts": ["comcast.net"], "type": "isp"},
    "apple": {"costs": "paid", "hosts": ["privaterelay.appleid.com"], "type": "forwarding"},
    "iki.fi": {"costs": "paid", "hosts": ["iki.fi"], "type": "forwarding"},
    "corp": {"costs": "paid", "hosts": ["vip.hostmail.net"], "type": "mailbox"},
    "alias": {"costs": "free", "hosts": ["burner.net"], "type": "forwarding"},
    "iana": {"hosts": ["example.com", "test.de"], "type": "reserved"},
}
SITES: dict[str, Any] = {
    "squarespace.com": {
        "ads": False,
        "api": True,
        "cloud": "AWS",
        "costs": "paid",
        "custom_domain": True,
        "expire_days": 60,
        "feeds": ["rss"],
        "free_hostname_limit": 1,
        "hosted": "IE",
        "hosts": ["squarespace.com"],
        "jurisdiction": "US",
        "markdown": True,
        "ns_suffixes": ["ns.example.org"],
        "post_methods": ["web"],
        "public": True,
        "record_types": ["A"],
        "remark": "Made-up remark.",
        "revalidation_days": 365,
        "signup_verification": "email",
        "since": 2004,
        "status": "active",
        "type": "builder",
        "updates": "dynamic",
        "url": "https://www.example.org/",
    },
    "first.example": {"hosts": ["shared-host.net"], "status": "active", "type": "web"},
    "second.example": {"hosts": ["shared-host.net"], "status": "active", "type": "web"},
    "typepad.com": {
        "hosts": ["typepad.com"],
        "public": False,
        "status": "discontinued",
        "type": "blog",
        "until": 2025,
    },
    "github": {"hosts": ["github.io"], "public": True, "remark": "", "status": "a", "type": "web"},
    "google": {
        "hosts": ["sites.google.com"],
        "public": True,
        "remark": "",
        "status": "active",
        "type": "builder",
    },
}
OBSERVED: dict[str, Any] = {
    "version": 1,
    "t": 1798070637,
    "domains": {
        "seen.net": {
            "provider": "tempmail.example.org",
            "firstseen": 1746310000,
            "lastseen": 1798070000,
        },
        "sold.edu.pl": {"provider": "x.example.org", "firstseen": 0, "lastseen": 1798070000},
    },
}
SCHOOLS: list[dict[str, Any]] = [
    {
        "name": "Sample University",
        "country": "Canada",
        "alpha_two_code": "CA",
        "state-province": "Quebec",
        "domains": ["sample-uni.net", "uni-sample.de"],
        "web_pages": ["https://www.example.org/"],
    },
    {
        "name": "Sample College",
        "country": "Canada",
        "alpha_two_code": "CA",
        "state-province": None,
        "domains": ["sample-uni.net"],
        "web_pages": ["https://www.example.org/college"],
    },
    # The real list also names a Japanese prefecture.
    {
        "name": "Sample Public Body",
        "country": "Japan",
        "domains": ["pref.sample.lg.jp", "sample-uni.nic.in"],
    },
]


COLLECTED = [
    "both.net",
    "namecheap.com",
    "throwaway.github.io",
    "burned.uk.com",
    "1a2b3c.mil.pl",
    "blst.gov",
    "cad.edu.gr",
    "uk.com",
    "junk.squarespace.com",
    "sample-uni.net",
]


def _filler(count: int, start: str = "filler") -> list[str]:
    return [f"{start}{number}.net" for number in range(count)]


def _files() -> dict[str, str]:
    mail = {f"m{n}": {"costs": "free", "hosts": [n], "type": "mailbox"} for n in _filler(1_400)}
    site = {f"s{n}": {"hosts": [n], "status": "active", "type": "web"} for n in _filler(1_300, "s")}
    seen = {n: {"provider": "p", "firstseen": 1, "lastseen": 1} for n in _filler(1_000, "o")}
    uni = [{"name": n, "country": "X", "domains": [n]} for n in _filler(5_000, "u")]
    rules = "\n".join(f"f{number}.pl" for number in range(5_000))
    return {
        "public_suffix_list.dat": SUFFIXES.replace("\nnz\n", f"\nnz\n{rules}\n"),
        "mailservices.json": json.dumps(SERVICES | mail),
        "hosting.json": json.dumps(SITES | site),
        "disposable_email_blocklist.conf": "\n".join(
            ["# comment", "mailinator.com", "burner.net", *_filler(6_000, "d")]
        ),
        "data.json": json.dumps(OBSERVED | {"domains": OBSERVED["domains"] | seen}),
        "world_universities_and_domains.json": json.dumps(SCHOOLS + uni),
        "domains.json": json.dumps(
            [
                "gmail.com",
                "mixed.net",
                "both.net",
                "Bücher.de",
                "mixed-tenant.uk.com",
                "nyc.comcast.net",
                "squarespace.com",
                *_filler(15_000, "k"),
            ]
        ),
        "domains.txt": "\n".join([*COLLECTED, *_filler(50_000, "c")]),
        "CHANGELOG.md": "# Changelog\n\n### 1.16.45 (2026-12-24)\n\n### 1.16.44 (2026-12-23)\n",
    }


@pytest.fixture(scope="module")
def files() -> dict[str, str]:
    return _files()


Run = Callable[..., Any]


@pytest.fixture
def run(settings: Settings, files: dict[str, str]) -> Run:
    async def call(
        *domains: str,
        seen: list[httpx.Request] | None = None,
        replace: dict[str, str] | None = None,
    ) -> Any:
        served = files | (replace or {})

        def handler(request: httpx.Request) -> httpx.Response:
            if seen is not None:
                seen.append(request)
            name = request.url.path.rsplit("/", 1)[-1]
            return httpx.Response(200, text=served[name]) if name in served else httpx.Response(404)

        gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
        adapter = email_domains.build_adapters(settings, gateway)[0]
        try:
            return await call_adapter(adapter, CLASSIFY, {"domains": list(domains)})
        finally:
            await gateway.close()

    return call


async def _one(run: Run, value: str) -> dict[str, Any]:
    return (await run(value)).data["domains"][0]


async def test_a_full_row_and_the_answer_around_it(run: Run) -> None:
    seen: list[httpx.Request] = []
    result = await run("mail.gmail.com", "www.acme.co.uk", seen=seen)
    row = result.data["domains"][0]
    read_at = row["listed_in"][0]["read_at"]
    assert row == {
        "id": "domain:mail.gmail.com",
        "given": ["mail.gmail.com"],
        "host": "mail.gmail.com",
        "registered_domain": "gmail.com",
        "registered_domain_unicode": None,
        "public_suffix": "com",
        "subdomain": "mail",
        "is_private_suffix": False,
        "suffix_operator": None,
        "suffix_operator_website": None,
        "suffix_contact": None,
        "suffix_contact_label": None,
        "platform_domain": None,
        "ending_is_listed": True,
        "kind": "free",
        "personal_mail": "yes",
        "why": "gmail.com is a free mail service.",
        "mail_service": {
            "provider": "gmail.com",
            "service_type": "mailbox",
            "cost": "free",
            "country": "US",
            "hosted_in": "US",
            "cloud": "Google Cloud",
            "signup_checks": ["mobile"],
            "discontinued": None,
            "remark": "Made-up remark.",
            "mail_servers": ["mx1.example.org"],
            "retired_domain": False,
        },
        "site_host": None,
        "schools": [],
        "listed_in": [
            {
                "list": "mail_services",
                "says": "mailbox",
                "listed_domain": "gmail.com",
                "list_date": None,
                "read_at": read_at,
            },
            {
                "list": "free_or_disposable",
                "says": "free or disposable",
                "listed_domain": "gmail.com",
                "list_date": "2026-12-24",
                "read_at": result.data["lists"][6]["read_at"],
            },
        ],
        "url": (
            "https://github.com/disposable/static-disposable-lists/blob/master/mailservices.json"
        ),
    }
    data = result.data
    assert (data["count"], data["total"], data["values_given"]) == (2, 2, 2)
    assert data["kinds"] == {"free": 1, "not_on_any_list": 1}
    assert data["registered_domains"] == ["acme.co.uk", "gmail.com"]
    assert "No domain you passed was sent anywhere" in data["note"]
    assert {entry["list"]: entry["list_date"] for entry in data["lists"]}["fakefilter"] == (
        "2026-12-24"
    )
    assert (result.page.total, result.page.next_cursor) == (2, None)
    primitive = result.primitives[0]
    assert (primitive.id, primitive.kind) == ("domain:mail.gmail.com", "entity")
    assert primitive.identifiers == {"domain": "gmail.com", "host": "mail.gmail.com"}
    assert primitive.attributes["lists"] == ["mail_services", "free_or_disposable"]
    # Only whole files are asked for, and no request holds a domain from the caller.
    assert {str(request.url) for request in seen} == set(result.source_urls)
    assert {request.url.host for request in seen} == {"raw.githubusercontent.com"}
    assert not any("acme" in str(request.url) or request.content for request in seen)


@pytest.mark.parametrize(
    ("value", "registered", "suffix", "subdomain"),
    [
        ("com", None, "com", None),
        ("COM", None, "com", None),
        ("example.COM", "example.com", "com", None),
        ("b.acme.com", "acme.com", "com", "b"),
        ("acme.co.uk", "acme.co.uk", "co.uk", None),
        ("a.b.acme.com.au", "acme.com.au", "com.au", "a.b"),
        ("ck", None, "ck", None),
        ("test.ck", None, "test.ck", None),
        ("a.b.test.ck", "b.test.ck", "test.ck", "a"),
        ("www.ck", "www.ck", "ck", None),
        ("www.www.ck", "www.ck", "ck", "www"),
        ("c.kobe.jp", None, "c.kobe.jp", None),
        ("a.b.c.kobe.jp", "b.c.kobe.jp", "c.kobe.jp", "a"),
        ("city.kobe.jp", "city.kobe.jp", "kobe.jp", None),
        ("www.city.kobe.jp", "city.kobe.jp", "kobe.jp", "www"),
        ("www.食狮.公司.cn", "xn--85x722f.xn--55qx5d.cn", "xn--55qx5d.cn", "www"),
        ("a.b.unlisted", "b.unlisted", "unlisted", "a"),
        ("shop.myshopify.com", "shop.myshopify.com", "myshopify.com", None),
        ("a.shop.myshopify.com", "shop.myshopify.com", "myshopify.com", "a"),
        ("us-1.compute.amazonaws.com", None, "us-1.compute.amazonaws.com", None),
        ("i.us-1.compute.amazonaws.com", "i.us-1.compute.amazonaws.com", None, None),
        ("compute.amazonaws.com", "amazonaws.com", "com", "compute"),
    ],
)
async def test_the_public_suffix_algorithm(
    run: Run, value: str, registered: str | None, suffix: str | None, subdomain: str | None
) -> None:
    row = await _one(run, value)
    assert row["registered_domain"] == registered
    assert row["public_suffix"] == (suffix or "us-1.compute.amazonaws.com")
    assert row["subdomain"] == subdomain


@pytest.mark.parametrize(
    ("value", "kind", "personal"),
    [
        ("yahoo.com.br", "free", "yes"),
        ("hey.com", "paid_mailbox", "likely"),
        ("nocost.net", "unclear", "likely"),
        ("comcast.net", "internet_provider", "likely"),
        ("privaterelay.appleid.com", "relay", "yes"),
        ("appleid.com", "not_on_any_list", "not_known"),
        ("www.iki.fi", "relay", "yes"),
        ("iki.fi", "relay", "yes"),
        ("mailinator.com", "disposable", "yes"),
        ("x.mailinator.com", "disposable", "yes"),
        # A hand-checked throwaway list beats every other list and any ending.
        ("burner.net", "disposable", "yes"),
        ("sold.edu.pl", "disposable", "yes"),
        ("sample-uni.net", "education", "no"),
        ("uni-sample.de", "education", "no"),
        ("www.uni-sample.de", "education", "no"),
        ("sample.ac.uk", "education", "no"),
        ("austin.k12.tx.us", "education", "no"),
        ("acc.cc.tx.us", "education", "no"),
        ("sample.school.nz", "education", "no"),
        ("sample.edu.pl", "not_on_any_list", "not_known"),
        ("irs.gov", "government", "no"),
        ("www.gov.uk", "government", "no"),
        ("mofa.go.jp", "government", "no"),
        # Acre, a state of Brazil, not a school.
        ("sample.ac.gov.br", "government", "no"),
        ("dot.state.tx.us", "government", "no"),
        ("ci.dallas.tx.us", "government", "no"),
        ("acme.tx.us", "not_on_any_list", "not_known"),
        # Ascension Island.
        ("acme.ac", "not_on_any_list", "not_known"),
        ("acme.com.ac", "not_on_any_list", "not_known"),
        ("mixed.net", "unclear", "likely"),
        ("both.net", "unclear", "likely"),
        ("bücher.de", "unclear", "likely"),
        ("namecheap.com", "unclear", "not_known"),
        # A subdomain of a mail service may hold the provider's own staff.
        ("corp.gmail.com", "unclear", "not_known"),
        ("staff.hey.com", "unclear", "not_known"),
        ("office.comcast.net", "unclear", "not_known"),
        ("nyc.comcast.net", "internet_provider", "likely"),
        ("vip.hostmail.net", "paid_mailbox", "likely"),
        ("www.vip.hostmail.net", "paid_mailbox", "likely"),
        ("a.vip.hostmail.net", "unclear", "not_known"),
        ("smtp.gmail.com", "free", "yes"),
        ("x.privaterelay.appleid.com", "relay", "yes"),
        # A name on a throwaway list is never called unlisted, government or a school.
        ("throwaway.github.io", "unclear", "not_known"),
        ("aa.burned.uk.com", "unclear", "not_known"),
        ("mixed-tenant.uk.com", "unclear", "likely"),
        ("uk.com", "unclear", "not_known"),
        ("junk.squarespace.com", "unclear", "not_known"),
        ("1a2b3c.mil.pl", "unclear", "not_known"),
        ("sample.mil.pl", "not_on_any_list", "not_known"),
        ("blst.gov", "unclear", "not_known"),
        ("aa.cad.edu.gr", "unclear", "not_known"),
        ("sample.edu.gr", "education", "no"),
        ("city.sample.lg.jp", "government", "no"),
        ("pref.sample.lg.jp", "government", "no"),
        ("sample.bel.tr", "government", "no"),
        ("sample.nic.in", "government", "no"),
        ("nic.in", "government", "no"),
        ("sample-uni.nic.in", "education", "no"),
        ("gov.scot", "government", "no"),
        ("www.gov.scot", "government", "no"),
        ("gov.je", "government", "no"),
        ("acme.je", "not_on_any_list", "not_known"),
        ("town.sample.ma.us", "government", "no"),
        ("co.dallas.tx.us", "government", "no"),
        ("fs.fed.us", "government", "no"),
        # The ending a registry sets aside counts. A private one such as edu.eu.org does not.
        ("acme.edu.eu.org", "not_on_any_list", "not_known"),
        ("alum.sample-uni.net", "education", "not_known"),
        ("student.sample.ac.uk", "education", "not_known"),
        # Post University, not a school's alumni mail.
        ("post.edu", "education", "no"),
        ("acme.squarespace.com", "shared_site", "not_known"),
        ("www.squarespace.com", "unclear", "likely"),
        ("typepad.com", "shared_site", "not_known"),
        ("sites.google.com", "shared_site", "not_known"),
        ("google.com", "not_on_any_list", "not_known"),
        ("acme.github.io", "shared_site", "not_known"),
        ("acme.uk.com", "not_on_any_list", "not_known"),
        ("github.io", "shared_ending", "not_known"),
        ("co.uk", "shared_ending", "not_known"),
        ("example.com", "reserved", "not_known"),
        ("acme.local", "reserved", "not_known"),
        ("test.de", "not_on_any_list", "not_known"),
        ("acme.com", "not_on_any_list", "not_known"),
        ("notgmail.com", "not_on_any_list", "not_known"),
    ],
)
async def test_kinds(run: Run, value: str, kind: str, personal: str) -> None:
    row = await _one(run, value)
    assert (row["kind"], row["personal_mail"]) == (kind, personal)
    assert row["why"]


GOVERNMENT = """
    gov mil gc.ca gv.at gv.ao dni.us nsn.us parliament.nz police.uk nhs.uk riik.ee nic.in mi.th
    go.cr go.id go.jp lg.jp go.ke go.kr go.th go.tz go.ug bel.tr pol.tr tsk.tr muni.il idf.il
    kommune.no herad.no suohkan.no tjielte.no dep.no stat.no leg.br jus.br mp.br def.br tc.br
    gop.pk gos.pk gok.pk gog.pk gkp.pk gov.uk gob.mx gouv.fr govt.nz gub.uy mil.kr sp.gov.br
"""
EDUCATION = """
    edu school.nz school.za ed.ao ed.ci ed.cr ed.jp es.kr hs.kr ms.kr sc.kr kg.kr sc.ke sc.tz
    sc.ug edu.au ac.jp sch.id k12.tr univ.sn cc.tx.us
"""


@pytest.mark.parametrize(
    ("endings", "kind"),
    [
        (GOVERNMENT, "government"),
        (EDUCATION, "education"),
        # Ascension Island, Luhansk in Ukraine, Gorizia in Italy and names sold to anyone.
        ("com ac co.uk lg.ua go.it mil.pl edu.pl edu.kg edu.rs tx.us", None),
    ],
)
def test_which_endings_are_set_aside(endings: str, kind: str | None) -> None:
    found = {name: email_domains._set_aside(name, f"acme.{name}", None) for name in endings.split()}
    assert found == dict.fromkeys(endings.split(), kind)


@pytest.mark.parametrize("name", "gov.scot gov.wales gov.je gov.im gov.gg fed.us".split())
def test_government_names_under_an_open_ending(name: str) -> None:
    assert email_domains._set_aside(name.split(".")[1], name, None) == "government"


async def test_the_reason_covers_the_list_and_the_ending(run: Run) -> None:
    rows = (await run("throwaway.github.io", "blst.gov", "corp.gmail.com", "alum.sample.edu")).data
    tenant, public, staff, alumni = (row["why"] for row in rows["domains"])
    assert "throwaway.github.io is on a long collected list of throwaway mail" in tenant
    assert "belongs to one of them, not to GitHub, Inc." in tenant
    assert "long collected list" in public
    assert "set aside for public bodies" in public
    assert staff.startswith("Only the parent domain gmail.com is listed")
    assert alumni.endswith("It may be one person's own mailbox.")


async def test_a_bare_ending_says_whose_it_is(run: Run) -> None:
    rows = (await run("github.io", "co.uk", "Com", "old-names.de")).data["domains"]
    private, public, single, grandfathered = rows
    assert private["why"].endswith("The name itself belongs to GitHub, Inc.")
    assert "such as acme.co.uk" in public["why"]
    assert single["why"].startswith("com is only an ending or a name")
    assert "share" not in single["why"]
    assert grandfathered["suffix_operator"] is None
    assert grandfathered["why"].endswith("The name itself belongs to its operator.")


async def test_who_runs_an_ending_comes_with_a_contact_label(run: Run) -> None:
    shop, hub, rules = (await run("a.myshopify.com", "a.github.io", "a.uk.com")).data["domains"]
    assert shop["suffix_operator_website"] == "https://www.example.org"
    assert shop["suffix_contact"] == "Pat Sample <pat@example.org>"
    assert "person" in shop["suffix_contact_label"]
    assert hub["suffix_operator_website"] is None
    assert (rules["suffix_contact"], rules["suffix_contact_label"]) == (None, None)


async def test_a_site_host_keeps_every_published_field(run: Run) -> None:
    rows = (await run("a.squarespace.com", "shared-host.net", "typepad.com", "a.typepad.com")).data
    site, twice, closed, page = rows["domains"]
    assert site["site_host"] == {
        "provider": "squarespace.com",
        "service_type": "builder",
        "status": "active",
        "cost": "paid",
        "country": "US",
        "hosted_in": "IE",
        "cloud": "AWS",
        "allows_own_domain": True,
        "open_to_public": True,
        "signup_checks": ["email"],
        "since": 2004,
        "closed_year": None,
        "website": "https://www.example.org/",
        "remark": "Made-up remark.",
        "page_updates": "dynamic",
        "post_methods": ["web"],
        "markdown": True,
        "feeds": ["rss"],
        "api": True,
        "ads": False,
        "dns_record_types": ["A"],
        "name_server_domains": ["ns.example.org"],
        "expire_days": 60,
        "revalidation_days": 365,
        "free_hostname_limit": 1,
        "also_listed_under": [],
    }
    assert twice["site_host"]["provider"] == "first.example"
    assert twice["site_host"]["also_listed_under"] == ["second.example"]
    assert closed["why"] == (
        "typepad.com hosted sites or pages for many owners. The list says typepad.com has closed."
    )
    assert closed["site_host"]["closed_year"] == 2025
    assert "hosted sites" in page["why"]
    assert "likely one customer's page" in page["why"]


@pytest.mark.parametrize(
    ("value", "host"),
    [("💩.la", "xn--ls8h.la"), ("i❤️.la", "xn--i-7iq.la"), ("XN--LS8H.la", "xn--ls8h.la")],
)
async def test_an_emoji_name_is_a_domain(run: Run, value: str, host: str) -> None:
    row = await _one(run, value)
    assert (row["host"], row["registered_domain"]) == (host, host)


async def test_a_shared_ending_names_who_runs_it_and_who_does_not(run: Run) -> None:
    rows = (await run("a.acme.github.io", "www.github.io", "acme.myshopify.com")).data["domains"]
    tenant, front, shop = rows
    assert tenant["is_private_suffix"] is True
    assert tenant["suffix_operator"] == "GitHub, Inc."
    assert tenant["platform_domain"] == "github.io"
    assert tenant["registered_domain"] == "acme.github.io"
    assert "belongs to one of them, not to GitHub, Inc." in tenant["why"]
    assert front["why"].startswith("This is the front page of github.io")
    assert shop["suffix_operator"] == "Shopify"


async def test_a_tenant_never_takes_the_kind_of_its_platform(run: Run) -> None:
    row = await _one(run, "acme.iki.fi")
    assert (row["kind"], row["listed_in"]) == ("not_on_any_list", [])


async def test_what_the_lists_add_to_a_row(run: Run) -> None:
    rows = (await run("seen.net", "sample-uni.net", "closed.net", "squarespace.com")).data
    seen, school, closed, site = rows["domains"]
    assert seen["listed_in"][0] | {"read_at": None} == {
        "list": "fakefilter",
        "says": "disposable",
        "listed_domain": "seen.net",
        "list_date": "2026-12-24",
        "read_at": None,
        "throwaway_provider": "tempmail.example.org",
        "first_seen": "2025-05-03",
        "last_seen": "2026-12-23",
    }
    assert [entry["name"] for entry in school["schools"]] == ["Sample University", "Sample College"]
    assert school["schools"][0]["state"] == "Quebec"
    assert (school["schools"][0]["country"], school["schools"][0]["country_code"]) == (
        "Canada",
        "CA",
    )
    assert school["schools"][0]["web_pages"] == ["https://www.example.org/"]
    assert school["schools"][1]["state"] is None
    assert school["why"].endswith("A list that names throwaway mail holds it too.")
    assert "has closed" in closed["why"]
    assert site["site_host"]["website"] == "https://www.example.org/"
    assert site["site_host"]["allows_own_domain"] is True


async def test_a_domain_a_service_dropped_is_marked(run: Run) -> None:
    old, current = (await run("oldyahoo.net", "yahoo.com")).data["domains"]
    assert old["mail_service"]["retired_domain"] is True
    assert "no longer offers this domain" in old["why"]
    assert current["mail_service"]["retired_domain"] is False


@pytest.mark.parametrize(
    "value",
    [
        "https://www.Acme.com/contact?x=1#top",
        "http:/www.acme.com",
        "//www.acme.com",
        "www.acme.com:8080",
        "www.acme.com.",
        '"www.acme.com",',
        "<www.acme.com>",
        "http:\\\\www.acme.com\\x",
        "  www.acme.com ",
        "www.acme\u200b.com",
        "\u200ewww.acme.com",
        "ｗｗｗ.acme.com",
    ],
)
async def test_pasted_addresses_reduce_to_the_same_domain(run: Run, value: str) -> None:
    row = await _one(run, value)
    assert (row["host"], row["registered_domain"]) == ("www.acme.com", "acme.com")


@pytest.mark.parametrize(
    ("value", "why"),
    [
        ("", "blank"),
        ("Acme Roofing, Inc.", "not a company name"),
        ("acme.com, beta.com", "one domain"),
        ("10.0.0.1", "network address"),
        ("acme", "looks like acme.com"),
        ("AT&T", "looks like acme.com"),
        ("acme..com", "looks like acme.com"),
        ("-acme.com", "looks like acme.com"),
        ("xn--zz--.com", "looks like acme.com"),
        ("acme_corp.com", "looks like acme.com"),
        ("a" * 64 + ".com", "looks like acme.com"),
    ],
)
async def test_a_value_that_is_no_domain_says_why(run: Run, value: str, why: str) -> None:
    row = await _one(run, value)
    assert (row["kind"], row["host"], row["registered_domain"]) == ("not_a_domain", None, None)
    assert why in row["why"]


async def test_a_misspelled_ending_is_pointed_out(run: Run) -> None:
    row = await _one(run, "acme.con")
    assert row["ending_is_listed"] is False
    assert "Check the spelling" in row["why"]


async def test_repeated_values_share_one_row(run: Run) -> None:
    result = await run("GMAIL.com", "https://gmail.com/", "acme", "Acme", "münchen.de")
    rows = result.data["domains"]
    assert [row["given"] for row in rows] == [
        ["GMAIL.com", "https://gmail.com/"],
        ["acme", "Acme"],
        ["münchen.de"],
    ]
    assert rows[2]["registered_domain_unicode"] == "münchen.de"
    assert (result.data["count"], result.data["values_given"]) == (3, 5)
    assert len({primitive.id for primitive in result.primitives}) == 3


async def test_a_customer_page_is_told_from_the_site_host(run: Run) -> None:
    rows = (await run("acme.squarespace.com", "s1.net", "sites.google.com")).data
    page, host, google = rows["domains"]
    assert "likely one customer's page" in page["why"]
    assert "belongs to the host" in host["why"]
    assert "likely one customer's page" in google["why"]


async def test_the_shared_site_note_needs_a_path(run: Run) -> None:
    assert "linkedin.com" in (await run("linkedin.com/company/acme")).data["note"]
    assert "linkedin.com" not in (await run("https://linkedin.com/")).data["note"]


@pytest.mark.parametrize(
    "value",
    [
        "jo@example.org",
        "jo%40example.org",
        "jo%2540example.org",
        "jo&#64;example.org",
        "jo&#x40;example.org",
        "jo\uff20example.org",
        "mailto:jo@example.org",
        "https://acme.com/?to=jo@example.org",
    ],
)
async def test_an_email_address_is_refused_and_not_repeated(run: Run, value: str) -> None:
    seen: list[httpx.Request] = []
    with pytest.raises(ValidationError) as caught:
        await run("gmail.com", value, seen=seen)
    assert "only the part after the @" in str(caught.value)
    assert "Items to fix: 2" in str(caught.value)
    assert value not in str(caught.value)
    assert seen == []


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"domains": []},
        {"domains": ["acme.com"] * 101},
        {"domains": ["a" * 2_001]},
        {"domains": "acme.com"},
        {"domains": ["acme.com"], "limit": 5},
    ],
)
def test_invalid_options(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        email_domains.ClassifyDomains.model_validate(options)


@pytest.mark.parametrize(
    ("name", "text", "message"),
    [
        (
            "public_suffix_list.dat",
            SUFFIXES.split("// ===END PRIVATE")[0],
            "Public Suffix List could not be read: the end of the file is missing",
        ),
        ("public_suffix_list.dat", SUFFIXES, "Public Suffix List holds"),
        (
            "disposable_email_blocklist.conf",
            "\n".join(_filler(5_000)),
            "Disposable email domains blocklist holds 5,000 entries",
        ),
        ("domains.txt", "both.net\n", "Collected disposable email domains holds 1 entries"),
        ("mailservices.json", '{"a": {"hosts": ["a.net"]}}', "Mail service catalog no longer has"),
        ("mailservices.json", '{"a": {"type": "isp"}}', "no longer has the field 'hosts'"),
        ("hosting.json", '{"a": {"type": "web", "hosts": []}}', "the field 'status'"),
        ("data.json", '{"t": 1}', "FakeFilter no longer has the field 'domains'"),
        ("world_universities_and_domains.json", '[{"name": "A"', "University domains could not"),
        ("world_universities_and_domains.json", "[1]", "University domains could not"),
        ("domains.json", "[1]", "Free and disposable email domains could not"),
    ],
)
async def test_a_broken_list_is_named(run: Run, name: str, text: str, message: str) -> None:
    with pytest.raises(UpstreamError, match=message):
        await run("gmail.com", replace={name: text})


async def test_files_may_grow_past_their_present_size(run: Run, files: dict[str, str]) -> None:
    # The largest file held 2.3 million bytes in December 2026.
    name = "world_universities_and_domains.json"
    result = await run("acme.com", replace={name: files[name] + " " * 10_000_000})
    assert result.data["count"] == 1


async def test_an_unknown_release_date_stays_blank(run: Run) -> None:
    result = await run("mixed.net", replace={"CHANGELOG.md": "# Changelog\n"})
    assert result.data["domains"][0]["listed_in"][0]["list_date"] is None


async def test_one_download_serves_later_calls_and_failures_are_not_kept(
    settings: Settings, files: dict[str, str]
) -> None:
    requests = 0
    broken = True

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal requests
        requests += 1
        name = request.url.path.rsplit("/", 1)[-1]
        if broken and name == "hosting.json":
            return httpx.Response(404)
        return httpx.Response(200, text=files[name])

    gateway = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = email_domains.build_adapters(settings, gateway)[0]
    with pytest.raises(UpstreamError):
        await call_adapter(adapter, CLASSIFY, {"domains": ["gmail.com"]})
    broken = False
    await call_adapter(adapter, CLASSIFY, {"domains": ["gmail.com"]})
    after = requests
    await call_adapter(adapter, CLASSIFY, {"domains": ["acme.com"]})
    assert requests == after
    await gateway.close()


def test_the_descriptor(settings: Settings) -> None:
    gateway = HttpGateway(settings, resolve_dns=False)
    adapter = email_domains.build_adapters(settings, gateway)[0]
    assert adapter.primitive_capabilities() == {CLASSIFY}
    assert adapter.cacheable is False
    for word in ("MPL-2.0", "CC0-1.0", "MIT", "BSD-3-Clause"):
        assert word in (adapter.descriptor.license or "")
