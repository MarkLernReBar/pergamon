"""Every company, site and page here is made up."""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import UnsafeUpstreamURL, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import company_sites
from pergamon.providers.company_sites import build_adapters

SOFTWARE = "site.software"
CLAIMS = "claims.read"
SIGNS = "software.signatures"
Reply = httpx.Response
Site = dict[str, Any]

_FILLER = (
    "<p>Thank you for stopping by. Our office is open Monday through Friday and the phone is "
    "answered by a real person. Call 555-0100 or write to hello@example.org and somebody will "
    "get back to you the same day. Read on to learn what the work looks like, how a visit is "
    "planned and what happens after the first call. Parking is behind the building.</p>"
)


def page(
    body: str, *, title: str = "Home", nav: str = "", head: str = "", filler: bool = True
) -> str:
    """The usual frame of a small company website."""
    return (
        f"<!DOCTYPE html><html lang='en'><head><meta charset='utf-8'><title>{title}</title>{head}"
        "<script src='https://www.googletagmanager.com/gtag/js?id=G-TEST'></script></head><body>"
        f"<header><a href='/'>Home</a><nav><ul>{nav}<li><a href='/blog/'>Blog</a></li>"
        "<li><a href='/privacy-policy'>Privacy</a></li></ul></nav></header>"
        f"<main>{body}{_FILLER if filler else ''}</main>"
        "<footer><a href='https://www.facebook.com/acme/login'>Facebook</a>"
        "<a href='mailto:hello@example.org'>Email</a><p>&copy; 2026</p></footer></body></html>"
    )


def link(url: str, text: str = "Learn more") -> str:
    return f"<li><a href='{url}'>{text}</a></li>"


class Web:
    """Made-up websites behind a mock transport, with a list of what was asked for."""

    def __init__(self, sites: dict[str, Any]) -> None:
        self.sites = sites
        self.asked: list[str] = []
        self.agents: set[str] = set()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        self.asked.append(f"{url.host}{url.raw_path.decode()}")
        self.agents.add(request.headers["user-agent"])
        site = self.sites.get(url.host)
        if site is None:
            raise httpx.ConnectError("no such host")
        found = (
            site.get(url.raw_path.decode(), site.get(url.path)) if isinstance(site, dict) else site
        )
        if isinstance(found, Exception):
            raise found
        if callable(found):
            found = found(request)
        if found is None:
            return httpx.Response(404, html="<h1>Not found</h1>")
        return httpx.Response(200, html=found) if isinstance(found, str) else found


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


def adapter_for(web: Callable[[httpx.Request], httpx.Response], settings: Settings) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(web), resolve_dns=False)
    return build_adapters(settings, http)[0]


async def ask(
    settings: Settings,
    site: Any,
    capability: str = SOFTWARE,
    host: str = "acme.example",
    **options: Any,
) -> tuple[dict[str, Any], Web]:
    """Read one site. A plain string is a home page and a dict maps paths to pages."""
    if isinstance(site, str):
        site = {"/": site}
    sites = site if any("." in key and "/" not in key for key in site) else {host: site}
    web = Web(sites)
    result = await call_adapter(adapter_for(web, settings), capability, {"domain": host, **options})
    assert result.source_urls and result.primitives
    return result.data, web


# --- software, one home page for each product address

_PRODUCT_PAGES: list[tuple[str, str, str, str | None, str]] = [
    (
        "link",
        "https://birchpm.appfolio.com/connect/users/sign_in",
        "AppFolio Property Manager",
        "birchpm",
        "Tenant login",
    ),
    (
        "link",
        "https://birchpm.appfolio.com/oportal/users/log_in",
        "AppFolio Property Manager",
        "birchpm",
        "Owner login",
    ),
    (
        "script",
        "https://birchpm.appfolio.com/javascripts/listing.js",
        "AppFolio Property Manager",
        "birchpm",
        "",
    ),
    (
        "frame",
        "//birchpm.appfolio.com/listings?theme=1",
        "AppFolio Property Manager",
        "birchpm",
        "",
    ),
    (
        "link",
        "http://cedarhomes.managebuilding.com/Resident/portal/login",
        "Buildium",
        "cedarhomes",
        "Pay rent",
    ),
    (
        "link",
        "https://dovetail.propertyware.com/tenants.html",
        "Propertyware",
        "dovetail",
        "Tenants",
    ),
    ("link", "https://elmtree.twa.rentmanager.com/", "Rent Manager", "elmtree", "Residents"),
    (
        "link",
        "https://fernview.securecafe.com/residentservices/fernview/userlogin.aspx",
        "Yardi RentCafe",
        "fernview",
        "Login",
    ),
    (
        "link",
        "https://www.rentcafe.com/residentservices/fern-view/userlogin.aspx",
        "Yardi RentCafe",
        "fern-view",
        "Login",
    ),
    (
        "link",
        "https://grovepark.residentportal.com/auth",
        "Entrata ResidentPortal",
        "grovepark",
        "Residents",
    ),
    ("link", "https://harborrow.loftliving.com/login", "RealPage LOFT", "harborrow", "Residents"),
    (
        "link",
        "https://ivygate.myresman.com/Portal/Access/SignIn/IVY",
        "ResMan",
        "ivygate",
        "Residents",
    ),
    ("script", "https://app.rentvine.com/public/widget/init.js", "Rentvine", None, ""),
    ("link", "https://app.doorloop.com/tenant-portal/login", "DoorLoop", None, "Tenants"),
    ("link", "https://app.tenantcloud.com/login", "TenantCloud", None, "Tenants"),
    ("link", "https://app.propertymeld.com/tenant/juniper/", "Property Meld", "juniper", "Repairs"),
    ("frame", "https://showmojo.com/e/l/1a2b3c", "ShowMojo", None, ""),
    ("link", "https://app.tenantturner.com/listings/kite", "Tenant Turner", None, "See it"),
    ("link", "https://login.clickpay.com/larkhill/", "ClickPay", "larkhill", "Pay"),
    ("link", "https://mapleoak.cincwebaxis.com/", "CINC WebAxis", "mapleoak", "Homeowners"),
    ("link", "https://home.vantaca.net/public?modal=login", "Vantaca Home", None, "Homeowners"),
    ("script", "https://d2q3n06xhbi0am.cloudfront.net/widget.js", "Hostaway", None, ""),
    (
        "link",
        "https://bookings-northshore.escapia.com/DesktopDefault.aspx?cat1=1",
        "Escapia",
        "northshore",
        "Book",
    ),
    ("frame", "https://booking.hospitable.com/widget/0000/1", "Hospitable", None, ""),
    ("form", "https://bookings8.rmscloud.com/Search/Index/9999/1/", "RMS Cloud", "9999", ""),
    (
        "frame",
        "https://portal.smartmoving.com/embedded/quote?companyId=0000&branchId=1",
        "SmartMoving",
        "0000",
        "",
    ),
    (
        "frame",
        "https://orchardmovers.moveitpro.com/iframe/get_moving_quote?b_id=1",
        "MoveitPro",
        "orchardmovers",
        "",
    ),
    (
        "link",
        "https://portal.haulerhero.com/app/login?bid=pinehaul",
        "Hauler Hero",
        "pinehaul",
        "Pay my bill",
    ),
    (
        "link",
        "https://clienthub.getjobber.com/hubs/0000-aaaa/public/requests/1/new",
        "Jobber",
        "0000-aaaa",
        "Get a quote",
    ),
    (
        "script",
        "https://embed.scheduler.servicetitan.com/scheduler-v1.js",
        "ServiceTitan",
        None,
        "",
    ),
    ("frame", "https://book.housecallpro.com/book/Quarry/0000", "Housecall Pro", None, ""),
    (
        "link",
        "https://app.playbypoint.com/f/riverclub/memberships",
        "PlayByPoint",
        "riverclub",
        "Book a court",
    ),
    (
        "link",
        "https://app.flightschedulepro.com/Account/Login",
        "Flight Schedule Pro",
        None,
        "Student login",
    ),
    ("frame", "https://app.digifabster.com/Sprocket/widget/upload/", "DigiFabster", "Sprocket", ""),
    ("link", "https://0000.portal.athenahealth.com/", "athenahealth", "0000", "Patient portal"),
    ("link", "https://mychart.stgeneric.example/MyChart/", "Epic MyChart", None, "MyChart"),
]
_HOW = {
    "link": "<p><a class='btn' href='{0}'>{1}</a></p>",
    "script": "<div id='w'></div><script async src='{0}'></script>",
    "frame": "<iframe data-src='{0}' title='' width='100%'></iframe>",
    "form": "<form method='get' action='{0}'><input name='q'></form>",
}


@pytest.mark.parametrize(("where", "url", "product", "account", "text"), _PRODUCT_PAGES)
async def test_product_addresses(
    settings: Settings, where: str, url: str, product: str, account: str | None, text: str
) -> None:
    data, _ = await ask(settings, page(_HOW[where].format(url, text)))
    assert data["status"] == "found"
    [row] = data["products"]
    assert (row["product"], row["account"], row["found_as"]) == (product, account, where)
    assert row["page_url"] == "https://acme.example/"
    assert row["link_text"] == (text or None)
    assert row["confidence"] and row["caution"]


_NOT_A_SIGN = {
    "vendor marketing": link("https://www.appfolio.com/connect", "AppFolio"),
    "vendor help": link("https://help.appfolio.com/connect/login", "Help"),
    "wrong path": link("https://info.appfolio.com/listings")
    + link("https://www.appfolio.com/promo"),
    "host lookalike": link("https://birchpm.appfolio.com.evil.example/connect"),
    "suffix lookalike": link("https://notappfolio.com/connect"),
    "address in the query": link("https://out.example/?to=https://birchpm.appfolio.com/connect"),
    "name in the text": "<p>We moved from AppFolio to birchpm.appfolio.com/connect in May.</p>",
    "comment": "<!-- <a href='https://birchpm.appfolio.com/connect'>Old portal</a> -->",
    "inline script": "<script>var u='https://api.mews.com/distributor/distributor.min.js'</script>",
    "script product as a link": link("https://www.housecallpro.com/book", "Our app"),
    "vendor's public list": link("https://app.tenantturner.com/property-list?PageNumber=2"),
    "image": "<img src='https://birchpm.appfolio.com/listings/logo.png' alt='AppFolio'>",
    "public site of the vendor": link("https://mychart.org/", "MyChart"),
    "own page named MyChart": link("https://acme.example/mychart", "About MyChart"),
}


@pytest.mark.parametrize("body", _NOT_A_SIGN.values(), ids=_NOT_A_SIGN)
async def test_no_sign(settings: Settings, body: str) -> None:
    data, _ = await ask(settings, {"/": page(body), "/mychart": page("<p>How it works.</p>")})
    assert data["status"] == "no_sign_found"
    assert data["products"] == []
    assert data["all_relevant_pages_read"] is True
    assert "never means the company uses no software" in " ".join(data["notes"])


async def test_pages_offered_are_read_and_others_are_not(settings: Settings) -> None:
    nav = (
        link("/about", "About")
        + link("/blog/owner-login-tips", "Owner login tips")
        + link("/residents/", "Residents")
        + link("/residents/faq", "Resident questions")
        + link("https://www.acme.example/book-now?ref=1#top", "Book")
        + link("/lease.pdf", "Rental application")
    )
    site = {
        "/": page("<h1>Acme</h1>", nav=nav),
        "/residents/": page(link("https://acmepm.appfolio.com/connect", "Resident sign in")),
        "/book-now?ref=1": page("<p>Call us.</p>"),
    }
    data, web = await ask(settings, site)
    assert web.asked == [
        "acme.example/",
        "acme.example/residents/",
        "acme.example/book-now?ref=1",
    ]
    assert web.agents == {"Pergamon/0.6"}
    [row] = data["products"]
    assert row["page_url"] == "https://acme.example/residents/"
    assert [p["url"] for p in data["pages_read"]] == [f"https://{u}" for u in web.asked]
    assert data["pages_not_read"] == [
        {"url": "https://acme.example/lease.pdf", "reason": "document"}
    ]
    assert data["all_relevant_pages_read"] is True


async def test_page_limit_is_told(settings: Settings) -> None:
    names = ("resident-login", "owner-login", "book-online", "pay-rent", "homes-for-rent", "quote")
    site = {f"/{n}": page("<p>Soon.</p>") for n in names}
    site["/"] = page("", nav="".join(link(f"/{n}", n.replace("-", " ")) for n in names))
    data, web = await ask(settings, site, max_pages=3)
    assert data["status"] == "partly_read"
    assert data["products"] == []
    assert len(data["pages_read"]) == 3
    # One page of each kind comes before a second page of the same kind.
    assert web.asked[1:] == ["acme.example/resident-login", "acme.example/book-online"]
    assert {row["reason"] for row in data["pages_not_read"]} == {"page_limit"}
    assert "page limit" in data["notes"][0]
    data, web = await ask(settings, site, max_pages=6)
    assert len(web.asked) == 6 and data["status"] == "partly_read"


async def test_page_below_an_offered_page(settings: Settings) -> None:
    nav = "".join(link(f"/homes-for-rent{p}", "Look") for p in ("", "/12-main-street", "/apply"))
    site = {p: page("") for p in ("/homes-for-rent", "/homes-for-rent/apply")}
    _, web = await ask(settings, site | {"/": page("", nav=nav)})
    assert web.asked[1:] == ["acme.example/homes-for-rent", "acme.example/homes-for-rent/apply"]


async def test_redirect_to_a_portal_is_a_sign(settings: Settings) -> None:
    site = {
        "/": page("", nav=link("/tenant-login", "Tenants") + link("/missing-portal", "Portal")),
        "/tenant-login": Reply(302, headers={"location": "https://acmepm.appfolio.com/connect"}),
    }
    data, web = await ask(settings, site)
    assert data["status"] == "found"
    assert data["products"][0]["found_as"] == "link_redirect"
    assert not any("appfolio" in url for url in web.asked)
    assert data["all_relevant_pages_read"] is True
    assert {r["reason"] for r in data["pages_not_read"]} == {"leaves_site", "not_found"}


async def test_many_accounts_two_systems_and_unknown_portals(settings: Settings) -> None:
    body = (
        link("https://elm.residentportal.com/", "Elm login")
        + link("https://oak.residentportal.com/", "Oak login")
        + link("https://acme.managebuilding.com/", "Owners")
        + link("https://portal.unknownvendor.example/a?email=pat@example.org", "Owner portal")
        + link("https://owners.acme.example/", "Owner statements")
        + link("https://news.example/story", "A story")
        + "<iframe src='https://www.google.com/maps/embed?pb=1'></iframe>"
    )
    data, _ = await ask(settings, page(body))
    entrata = next(p for p in data["products"] if p["product"].startswith("Entrata"))
    assert (entrata["accounts"], entrata["links_seen"]) == (["elm", "oak"], 2)
    assert data["more_than_one_system"] is True
    assert [u["url"] for u in data["unrecognised_links"]] == [
        "https://portal.unknownvendor.example/a",
        "https://owners.acme.example/",
    ]
    assert "example.org" not in json.dumps(data)


async def test_category_and_product_filters(settings: Settings) -> None:
    home = page(link("https://acme.managebuilding.com/", "Tenants"))
    data, _ = await ask(settings, home, category="moving")
    assert data["status"] == "no_sign_found"
    assert data["other_products_seen"] == ["Buildium"]
    assert data["products_looked_for"] >= 3
    data, _ = await ask(settings, home, product="buildium")
    assert data["products_looked_for"] == 1 and data["status"] == "found"
    data, web = await ask(settings, home, product="Procore")
    assert data["status"] == "not_covered" and data["products"] is None and web.asked == []
    assert "job ads" in data["notes"][0]
    data, web = await ask(settings, home, product="RealPage Accounting")
    assert data["status"] == "not_covered" and web.asked == []
    data, web = await ask(settings, home, product="Zorbware")
    assert data["status"] == "not_covered" and web.asked == []


async def test_a_vendor_is_not_its_own_customer(settings: Settings) -> None:
    home = page(link("https://demo-co.managebuilding.com/", "Resident login"))
    data, _ = await ask(settings, home, host="buildium.com")
    assert data["products"] == [] and data["own_products_ignored"] == ["Buildium"]


_POSSIBLE = [
    ("https://book.housecallpro.com/acme", "Housecall Pro"),
    ("https://client.housecallpro.com/customer_login", "Housecall Pro"),
    ("https://secure.ownerrez.com/acme/book", "OwnerRez"),
    ("https://acme.site.rentmanager.com/pay", "Rent Manager"),
    ("https://us2.cloudbeds.com/connect/abc123", "Cloudbeds"),
    ("https://birchpm.appfolio.com/connected-homes", "AppFolio Property Manager"),
]


@pytest.mark.parametrize(("url", "product"), _POSSIBLE)
async def test_an_unlisted_page_of_a_vendor_is_a_possible_sign(
    settings: Settings, url: str, product: str
) -> None:
    home = page(link("https://other.example/login", "Login") + link(url, "Log in"))
    data, _ = await ask(settings, home)
    assert data["status"] == "possible_sign" and data["products"] == []
    first, second = data["unrecognised_links"]
    assert (first["url"], first["possible_product"]) == (url, product)
    assert second["possible_product"] is None
    assert product in data["notes"][0]
    assert "None is linked" not in " ".join(data["notes"])
    data, _ = await ask(settings, home, product="Mews")
    assert data["status"] == "no_sign_found"
    assert data["unrecognised_links"][1]["possible_product"] is None


@pytest.mark.parametrize(
    ("url", "product"),
    [
        ("https://birchpm.appfolio.com", "AppFolio Property Manager"),
        ("https://birchpm.appfolio.com/", "AppFolio Property Manager"),
        ("https://birchpm.appfolio.com//connect", "AppFolio Property Manager"),
        ("https://birchpm.propertyware.com/", "Propertyware"),
    ],
)
async def test_bare_account_address(settings: Settings, url: str, product: str) -> None:
    data, _ = await ask(settings, page(link(url, "Tenant Login")))
    assert [(p["product"], p["account"]) for p in data["products"]] == [(product, "birchpm")]


@pytest.mark.parametrize(
    "tag",
    [
        "<iframe src='about:blank' data-lazy-src='{0}/listings'></iframe>",
        "<iframe src='about:blank' data-rocket-src='{0}/listings'></iframe>",
        "<iframe data-litespeed-src='{0}/listings'></iframe>",
        "<script data-rocket-src='{0}/javascripts/listing.js'></script>",
        "<form><button formaction='{0}/connect'>Log in</button></form>",
    ],
)
async def test_addresses_that_load_late(settings: Settings, tag: str) -> None:
    data, _ = await ask(settings, page(tag.format("https://birchpm.appfolio.com")))
    assert [p["account"] for p in data["products"]] == ["birchpm"]


@pytest.mark.parametrize(
    "product", ["DocketWise", "TrackTik", "FleetTrack", "MRI Software", "Availity", "Service"]
)
async def test_a_product_that_only_looks_alike(settings: Settings, product: str) -> None:
    data, web = await ask(settings, page(""), product=product)
    assert data["status"] == "not_covered" and web.asked == []
    assert "Avail:" not in data["notes"][0]
    signs = await call_adapter(adapter_for(Web({}), settings), SIGNS, {"query": product})
    assert signs.data["status"] in ("not_covered", "covered" if product == "Service" else "")


async def test_the_answer_names_what_was_looked_for(settings: Settings) -> None:
    for query, names in {
        "AppFolio": ["AppFolio Property Manager"],
        "Yardi Breeze Premier": ["Yardi RentCafe"],
        "Mews Systems": ["Mews"],
        "docket": ["Docket"],
    }.items():
        data, _ = await ask(settings, page(""), product=query)
        assert data["product_names_looked_for"] == names
    data, _ = await ask(settings, page(""))
    assert data["product_names_looked_for"] is None
    data, _ = await ask(settings, page(""), product="MRI Software")
    assert "RentPayment" in data["notes"][0]
    for query in ("__", "..."):
        with pytest.raises(ValidationError, match="letters or digits"):
            await ask(settings, page(""), product=query)


async def test_a_domain_that_leads_to_its_vendor_account(settings: Settings) -> None:
    for target, product in {
        "https://birch.lodgify.com/": "Lodgify",
        "https://birch.appfolio.com/listings": "AppFolio Property Manager",
    }.items():
        data, web = await ask(settings, {"/": Reply(301, headers={"location": target})})
        [row] = data["products"]
        assert (row["product"], row["account"], row["found_as"]) == (
            product,
            "birch",
            "link_redirect",
        )
        assert (data["status"], data["moved_to"]) == ("found", target)
        assert not any("birch" in url for url in web.asked)
    data, _ = await ask(settings, page(""), host="birch.lodgify.com")
    assert [(p["product"], p["found_as"]) for p in data["products"]] == [
        ("Lodgify", "site_address")
    ]
    assert data["own_products_ignored"] == []
    home = page(link("https://birch.lodgify.com/", "Demo"))
    for host in ("lodgify.com", "www.lodgify.com", "help.lodgify.com"):
        data, _ = await ask(settings, home, host=host)
        assert data["products"] == [] and data["own_products_ignored"] == ["Lodgify"]


# --- sites that cannot be read

_CHALLENGE = page("<p>Checking your browser.</p>", title="Just a moment...", filler=False)
_SHELL = (
    "<html><head><title>Acme</title></head><body><div id='root'></div>"
    "<noscript>Please enable JavaScript.</noscript><script src='/main.js'></script></body></html>"
)
_BAD_HOMES: dict[str, tuple[Any, str, str]] = {
    "forbidden": (Reply(403, html="<h1>Forbidden</h1>"), "refused", "refused"),
    "too many requests": (Reply(429, headers={"retry-after": "1"}), "refused", "refused"),
    "bot check with 503": (Reply(503, headers={"cf-mitigated": "challenge"}), "refused", "refused"),
    "bot check with 200": (_CHALLENGE, "refused", "bot_check"),
    "script bot check": (
        "<html><script src='https://ct.captcha-delivery.com/c.js'></script></html>",
        "refused",
        "bot_check",
    ),
    "meta refresh bot check": (
        "<html><head><meta http-equiv='refresh' content='0;/.well-known/sgcaptcha/?r=1'></head>",
        "refused",
        "bot_check",
    ),
    "blocked with 200": (
        "<html><title>Request Rejected</title><p>The requested URL was rejected. Please consult "
        "with your administrator. Your support ID is: 123</p></html>",
        "refused",
        "refused",
    ),
    "limited with 200": (
        page(
            "<h1>Your access to this site has been limited by the site owner</h1>",
            filler=False,
        ).replace("href='/", "data-x='/"),
        "refused",
        "refused",
    ),
    "for sale": (page("<h1>This domain is for sale</h1>", filler=False), "parked", "parked"),
    "parking script": (
        "<html><body><script src='https://img.sedoparking.com/a.js'></script></body></html>",
        "parked",
        "parked",
    ),
    "lander": ("<html><a href='/lander'>.</a><script>1</script></html>", "parked", "parked"),
    "server default page": (
        "<html><title>Welcome to nginx!</title><p>Thank you.</p></html>",
        "parked",
        "placeholder",
    ),
    "coming soon": (
        "<html><title>Acme</title><h1>Our new site is coming soon</h1></html>",
        "parked",
        "placeholder",
    ),
    "sold and forwarded": (
        Reply(301, headers={"location": "https://www.hugedomains.com/domain_profile.cfm?d=acme"}),
        "parked",
        "parked",
    ),
    "moved": (Reply(301, headers={"location": "https://newname.example/hi?x=1"}), "moved", "moved"),
    "moved by meta refresh": (
        "<html><meta http-equiv='Refresh' content=\"0; URL='https://newname.example/hi'\"></html>",
        "moved",
        "moved",
    ),
    "script shell": (_SHELL, "script_only", "script_only"),
    "almost empty": ("<html><a href='/x'>Acme</a></html>", "partly_read", "empty_page"),
}


@pytest.mark.parametrize("capability", [SOFTWARE, CLAIMS])
@pytest.mark.parametrize(("home", "status", "reason"), _BAD_HOMES.values(), ids=_BAD_HOMES)
async def test_unreadable_home(
    settings: Settings, home: Any, status: str, reason: str, capability: str
) -> None:
    data, web = await ask(settings, {"/": home}, capability)
    assert (data["status"], data["reason"]) == (status, reason)
    assert data["products" if capability == SOFTWARE else "claims"] is None
    assert data["all_relevant_pages_read"] is False
    assert data["notes"][0].startswith(
        ("The home page was not read because", "Only a part of the home", "acme.example leads")
    )
    assert web.asked == ["acme.example/"]
    if status == "moved":
        assert data["moved_to"] == "https://newname.example/hi"
    if capability == CLAIMS:
        assert set(data["topics"].values()) == {"not_read"}


async def test_script_shell_can_still_show_a_sign(settings: Settings) -> None:
    home = _SHELL.replace("/main.js", "https://acmepm.appfolio.com/javascripts/listing.js")
    data, _ = await ask(settings, home)
    assert data["status"] == "found" and data["reason"] == "script_only"
    assert "scripts" in data["notes"][0]


async def test_client_name_never_changes(settings: Settings) -> None:
    disguised = settings.model_copy(update={"user_agent": "Mozilla/5.0 (Windows NT 10.0)"})
    _, web = await ask(disguised, page(""))
    assert web.agents == {"Pergamon/0.6"}


async def test_refusal_is_not_repeated(settings: Settings) -> None:
    web = Web({"acme.example": {"/": Reply(403)}})
    adapter = adapter_for(web, settings)
    for capability in (SOFTWARE, CLAIMS, SOFTWARE):
        result = await call_adapter(adapter, capability, {"domain": "acme.example"})
        assert result.data["status"] == "refused"
        assert result.upstream_status == 403
    assert len(web.asked) == 1


async def test_refused_subpage_ends_the_read(settings: Settings) -> None:
    nav = link("/owner-login", "Owner login") + link("/book", "Book") + link("/pay", "Pay")
    site = {"/": page("", nav=nav), "/owner-login": Reply(403), "/book": page("")}
    data, web = await ask(settings, site)
    assert data["status"] == "partly_read"
    assert web.asked[-1] == "acme.example/owner-login"
    assert [r["reason"] for r in data["pages_not_read"]] == [
        "refused",
        "after_refusal",
        "after_refusal",
    ]


@pytest.mark.parametrize(("answer", "reason"), [(Reply(403), "refused"), (_CHALLENGE, "bot_check")])
async def test_a_refused_subpage_is_not_asked_again(
    settings: Settings, answer: Any, reason: str
) -> None:
    nav = link("/tenants", "Tenant login") + link("/about", "About")
    about = page("<p>We run 45 trucks.</p>")
    web = Web({"acme.example": {"/": page("", nav=nav), "/tenants": answer, "/about": about}})
    adapter = adapter_for(web, settings)
    for capability in (SOFTWARE, SOFTWARE, CLAIMS):
        data = (await call_adapter(adapter, capability, {"domain": "acme.example"})).data
        if capability == SOFTWARE:
            assert data["status"] == "partly_read"
            assert data["pages_not_read"] == [
                {"url": "https://acme.example/tenants", "reason": reason}
            ]
    assert web.asked.count("acme.example/tenants") == 1
    assert data["topics"]["trucks"] == "stated"


async def test_a_pause_is_no_refusal(settings: Settings) -> None:
    nav = link("/tenants", "Tenant login") + link("/pay-rent", "Pay rent")
    site = {"/": page("", nav=nav), "/tenants": Reply(503, headers={"retry-after": "60"})}
    web = Web({"acme.example": site})
    adapter = adapter_for(web, settings)
    data = (await call_adapter(adapter, SOFTWARE, {"domain": "acme.example"})).data
    assert {row["reason"] for row in data["pages_not_read"]} == {"wait"}
    assert "asked for a pause" in data["notes"][0]
    assert web.asked[-1] == "acme.example/tenants"
    with pytest.raises(UpstreamError, match="asked for a pause.*Ask again later"):
        await call_adapter(adapter, SOFTWARE, {"domain": "acme.example"})
    assert len(web.asked) == 2 and not adapter._refused
    # No wait is no pause, so the other page is read as well.
    site["/tenants"] = Reply(503, headers={"retry-after": "0"})
    web = Web({"acme.example": site})
    data = (
        await call_adapter(adapter_for(web, settings), SOFTWARE, {"domain": "acme.example"})
    ).data
    assert "wait" not in {row["reason"] for row in data["pages_not_read"]}
    assert "acme.example/pay-rent" in web.asked


async def test_a_wait_of_zero_is_no_pause(settings: Settings) -> None:
    nav = link("/tenants", "Tenant login") + link("/owners", "Owners")
    owners = page(link("https://birchpm.appfolio.com/oportal", "Log in"))
    down = Reply(503, headers={"retry-after": "0"})
    data, _ = await ask(settings, {"/": page("", nav=nav), "/tenants": down, "/owners": owners})
    assert data["status"] == "found"
    assert [row["reason"] for row in data["pages_not_read"]] == ["server_error"]


@pytest.mark.parametrize(
    "answer",
    [
        Reply(302, headers={"location": "https://acme.example:99999/x"}),
        Reply(302, headers={"location": "https://[bad/x"}),
        Reply(200, headers={"content-length": "abc"}),
    ],
)
async def test_a_broken_reply_keeps_the_rest(settings: Settings, answer: Any) -> None:
    nav = link("/tenants", "Tenant login") + link("/owners", "Owners")
    owners = page(link("https://birchpm.appfolio.com/oportal", "Log in"))
    data, _ = await ask(settings, {"/": page("", nav=nav), "/tenants": answer, "/owners": owners})
    assert data["status"] == "found"
    assert data["pages_not_read"][0]["reason"] == "connection_failed"
    with pytest.raises(UpstreamError, match="connection failed"):
        await ask(settings, {"/": answer})


_WORKING = {
    "homes for sale": "<p>On our website find many homes for sale. We manage 300 units.</p>",
    "coming soon": "<h1>Acme Rentals</h1><p>We manage 300 units. New listings coming soon.</p>",
    "login": "<h1>Acme</h1><p>New photos coming soon.</p><a href='/x/login'>Log in</a>",
}


@pytest.mark.parametrize("body", _WORKING.values(), ids=_WORKING)
async def test_a_small_working_site_is_not_parked(settings: Settings, body: str) -> None:
    portal = "<a href='https://birchpm.appfolio.com/connect'>Tenants</a>"
    data, _ = await ask(settings, page(body + portal, filler=False))
    assert data["status"] == "found" and data["reason"] not in ("parked", "placeholder")
    data, _ = await ask(settings, page(body, filler=False), CLAIMS)
    assert data["reason"] not in ("parked", "placeholder")
    if "300" in body:
        assert data["topics"]["units_managed"] == "stated"


@pytest.mark.parametrize(
    "text",
    [
        "The domain name acme.example is for sale",
        "acme.example may be for sale",
        "This website is for sale. Make an offer.",
        "This domain has expired.",
        "Domain for sale",
        "Buy this domain today",
    ],
)
async def test_parked_wording(settings: Settings, text: str) -> None:
    data, _ = await ask(settings, page(f"<h1>{text}</h1>", filler=False))
    assert (data["status"], data["reason"]) == ("parked", "parked")


async def test_script_only_subpage_leaves_doubt(settings: Settings) -> None:
    site = {"/": page("", nav=link("/portal", "Portal")), "/portal": _SHELL}
    data, _ = await ask(settings, site)
    assert data["status"] == "partly_read"
    assert data["pages_not_read"][0]["reason"] == "script_only"


async def test_www_and_plain_name(settings: Settings) -> None:
    sites: dict[str, Any] = {"www.acme.example": {"/": page("")}}
    data, web = await ask(settings, sites)
    assert data["site_url"] == "https://www.acme.example/"
    sites = {
        "acme.example": {
            "/": Reply(301, headers={"location": "http://www.acme.example/"}),
        },
        "www.acme.example": {
            "/": page("", nav=link("/portal", "Portal")),
            "/portal": page(""),
        },
    }
    data, web = await ask(settings, sites)
    assert data["status"] == "no_sign_found"
    assert web.asked == ["acme.example/", "www.acme.example/", "www.acme.example/portal"]


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        (httpx.ConnectTimeout("slow"), "timeout"),
        (httpx.ConnectError("[SSL: CERTIFICATE_VERIFY_FAILED] expired"), "tls"),
        (httpx.ConnectError("refused"), "connection_failed"),
        (httpx.ProxyError("403 Forbidden"), "network_blocked"),
        (httpx.ProxyError("502 Bad Gateway"), "connection_failed"),
        (Reply(500), "server_error"),
        (Reply(404), "not_found"),
        (Reply(301, headers={"location": "http://acme.example/"}), "http_only"),
        ("<html><body></body></html>", "empty_page"),
        (Reply(200), "empty_page"),
        ("<p>word </p>" * 400_000, "too_large"),
        (Reply(200, json={"status": "ok", "message": "Moved", "version": 3}), "not_html"),
        (Reply(200, json={}), "not_html"),
        ('{"status": "ok"}', "not_html"),
    ],
)
@pytest.mark.parametrize("capability", [SOFTWARE, CLAIMS])
async def test_unreachable_is_an_error(
    settings: Settings, answer: Any, reason: str, capability: str
) -> None:
    host = {"/": answer}
    web = Web({"acme.example": host, "www.acme.example": host})
    with pytest.raises(UpstreamError) as caught:
        await call_adapter(adapter_for(web, settings), capability, {"domain": "acme.example"})
    assert caught.value.details == {"domain": "acme.example", "reason": reason}
    assert "says nothing about the company" in caught.value.message
    # One try each, and the other name only after a fault that it may not share.
    faults = ("tls", "connection_failed", "timeout", "server_error", "not_found")
    assert len(web.asked) == (2 if reason in faults else 1)


async def test_redirect_loop(settings: Settings) -> None:
    site = {
        "/": Reply(302, headers={"location": "/a"}),
        "/a": Reply(302, headers={"location": "/"}),
    }
    with pytest.raises(UpstreamError, match="keeps redirecting"):
        await ask(settings, site)


async def test_time_limit(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    now = [100.0]

    async def sleep(seconds: float) -> None:
        now[0] += seconds

    monkeypatch.setattr(company_sites.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(company_sites.asyncio, "sleep", sleep)
    monkeypatch.setattr(company_sites, "_GAP", 12.0)
    site = {
        "/": page("", nav=link("/portal", "Portal") + link("/book", "Book") + link("/pay", "Pay")),
        **{path: page("") for path in ("/portal", "/book", "/pay")},
    }
    data, web = await ask(settings, site)
    assert web.asked == ["acme.example/", "acme.example/portal", "acme.example/book"]
    assert now[0] < 130
    assert data["status"] == "partly_read"
    assert {r["reason"] for r in data["pages_not_read"]} == {"time_limit"}


async def test_a_login_that_only_a_script_opens(settings: Settings) -> None:
    postback = "<a href=\"javascript:__doPostBack('a$b','')\">Sign in</a>"
    data, _ = await ask(settings, page(postback))
    assert data["status"] == "partly_read"
    assert data["pages_not_read"] == [{"url": "https://acme.example/", "reason": "script_link"}]
    assert "names no address" in data["notes"][0]
    for harmless in (
        "<a href='javascript:void(0)'>Residents</a>",
        '<a href="javascript:print()">Print</a>',
    ):
        data, _ = await ask(settings, page(harmless))
        assert data["status"] == "no_sign_found"


@pytest.mark.parametrize(
    ("body", "unread"),
    [
        ("<form method='post' action='/auth'><button>Sign in</button></form>", True),
        ("<form method='post'><input type='hidden' name='t'><button>Log In</button></form>", True),
        ("<button class='js-open'>Book Online</button>", True),
        ("<a href='#' class='js-open'>Pay Online</a>", True),
        ("<form action='/in'><input name='user'><button>Log in</button></form>", False),
        ("<button aria-haspopup='true'>Login</button>", False),
        ("<ul><li><a href='#'>Login</a><ul><li><a href='/a'>Help</a></li></ul></li></ul>", False),
        ("<a href='#in'>Login</a><div id='in'><form><input name='user'></form></div>", False),
    ],
)
async def test_a_login_button_without_an_address(
    settings: Settings, body: str, unread: bool
) -> None:
    data, _ = await ask(settings, page(body))
    assert data["status"] == ("partly_read" if unread else "no_sign_found")
    assert data["all_relevant_pages_read"] is not unread


async def test_a_button_that_names_its_address(settings: Settings) -> None:
    go = "location.href='https://birchpm.appfolio.com/connect'"
    data, _ = await ask(settings, page(f'<button onclick="{go}">Tenant Login</button>'))
    assert [p["account"] for p in data["products"]] == ["birchpm"]
    assert data["all_relevant_pages_read"] is True


async def test_accounts_of_several_companies(settings: Settings) -> None:
    body = "".join(link(f"https://{n}.managebuilding.com/", n) for n in ("elm", "oak", "yew"))
    data, _ = await ask(settings, page(body))
    assert "Some may belong to partners" in " ".join(data["notes"])


async def test_the_first_failure_is_told(settings: Settings) -> None:
    sites = {
        "acme.example": {"/": httpx.RemoteProtocolError("Server disconnected")},
        "www.acme.example": {"/": httpx.ProxyError("403 Forbidden")},
    }
    with pytest.raises(UpstreamError) as caught:
        await ask(settings, sites)
    assert caught.value.details == {"domain": "acme.example", "reason": "connection_failed"}


async def test_no_connection_is_kept(settings: Settings) -> None:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.headers["connection"] == "close"
        return httpx.Response(200, html=page(""))

    await call_adapter(adapter_for(answer, settings), SOFTWARE, {"domain": "acme.example"})


async def test_which_pages_are_worth_a_visit(settings: Settings) -> None:
    nav = (
        link("/members/online/lunch", "Lunch")
        + link("/x1", "How our board solved a hard budget year with one tenant portal")
        + link("/hr/pay-equity", "Pay Equity")
        + link("/classes/course-schedule", "Course schedule")
        + link("/reserve-studies", "Reserve Studies")
        + link("/supplier-members", "Supplier members")
        + link("/portal-help", "Portal help")
        + link("/portal", "Portal")
    )
    _, web = await ask(settings, page("", nav=nav))
    assert web.asked[1:] == [
        "acme.example/portal",
        "acme.example/portal-help",
        "acme.example/members/online/lunch",
    ]
    names = ("owners", "available-rentals", "owner-portal", "tenant-portal")
    nav = "".join(link(f"/{name}", "See") for name in names)
    _, web = await ask(settings, page("", nav=nav), max_pages=4)
    assert web.asked[1:] == [f"acme.example/{names[n]}" for n in (2, 1, 3)]
    nav = (
        link("/company/certified", "Certified members")
        + link("/contest", "Learn about the contest")
        + link("/files/about/kit.pdf", "Media kit")
        + link("/about", "About Acme")
    )
    _, web = await ask(settings, page("", nav=nav), CLAIMS, max_pages=2, topics=["founded"])
    assert web.asked[1:] == ["acme.example/about"]
    nav = "".join(
        link(f"/{n}", "See") for n in ("certifications", "a-certifications", "about/plan")
    )
    _, web = await ask(settings, page("", nav=nav), CLAIMS, max_pages=3)
    assert web.asked[2:] == ["acme.example/about/plan"]
    data, web = await ask(settings, page("", nav=link("/maintenance-request", "Repairs")))
    assert web.asked[1:] == ["acme.example/maintenance-request"]
    names = ("capabilities", "equipment-list", "quality", "quality/certifications", "facilities")
    nav = "".join(link(f"/{name}", "See") for name in names)
    topics = ["machines", "aerospace_quality"]
    _, web = await ask(settings, page("", nav=nav), CLAIMS, max_pages=4, topics=topics)
    assert web.asked[1:] == [f"acme.example/{n}" for n in ("capabilities", "quality", names[1])]


async def test_links_to_the_pages_of_a_vendor_are_no_sign(settings: Settings) -> None:
    body = (
        link("https://hello.showmojo.com/", "ShowMojo")
        + link("https://www.buildium.com/members-offer/", "Offer for members")
        + link("https://laws.example/pay-online-act.pdf", "Pay online act")
        + "<a href='https://portal.other.example/'><img alt='&nbsp;' src='/a.png'></a>"
    )
    data, _ = await ask(settings, page(body))
    assert data["status"] == "no_sign_found"
    assert [(r["url"], r["link_text"]) for r in data["unrecognised_links"]] == [
        ("https://portal.other.example/", None)
    ]


async def test_private_network_is_refused(settings: Settings) -> None:
    web = Web({})
    http = HttpGateway(settings, transport=httpx.MockTransport(web))

    async def lookup(host: str) -> None:
        raise UnsafeUpstreamURL(f"Upstream host resolves to a non-public address: {host}")

    http._check_dns = lookup  # type: ignore[method-assign]
    with pytest.raises(UnsafeUpstreamURL, match="non-public"):
        await call_adapter(build_adapters(settings, http)[0], SOFTWARE, {"domain": "acme.example"})
    assert web.asked == []


async def test_private_subpage_keeps_the_rest(settings: Settings) -> None:
    site = {
        "/": page(
            link("https://acme.managebuilding.com/", "Tenants"), nav=link("/portal", "Portal")
        ),
        "/portal": Reply(302, headers={"location": "https://acme.example:8443/x"}),
    }
    data, _ = await ask(settings, site)
    assert data["status"] == "found" and data["all_relevant_pages_read"] is False
    assert data["pages_not_read"][0]["reason"] == "private_address"


async def test_page_that_refreshes_itself(settings: Settings) -> None:
    head = "<meta http-equiv='refresh' content='300; url=https://acme.example/'>"
    nav = "".join(link(f"/{n}", n) for n in ("a", "b", "c", "d", "e"))
    data, _ = await ask(settings, page("<p>Hi.</p>", head=head, nav=nav, filler=False))
    assert data["status"] == "no_sign_found"


# --- claims


async def claims(settings: Settings, body: str, topic: str, **more: Any) -> list[dict[str, Any]]:
    data, _ = await ask(settings, page(body, **more), CLAIMS, topics=[topic])
    return data["claims"]


Row = tuple[str, int | None, int | None, str]
_STATED: list[tuple[str, str, list[Row]]] = [
    (
        "units_managed",
        "<p>We manage over 1,200 rental homes in two valleys.</p>",
        [("stated", 1200, None, "rental homes")],
    ),
    (
        "units_managed",
        "<p>Birch PM is a family firm. Our portfolio includes 350 doors.</p>",
        [("stated", 350, 350, "doors")],
    ),
    (
        "units_managed",
        "<div class='stat'><span>1,450</span><span>+</span><p>Units Managed</p></div>",
        [("stated", 1450, None, "Units Managed")],
    ),
    (
        "units_managed",
        "<div><h3>Properties under management</h3><p>86</p></div>",
        [("stated", 86, 86, "Properties under management")],
    ),
    (
        "units_managed",
        "<div><span class='elementor-counter-number' data-to-value='900' data-from-value='0'>"
        "0</span><div>Doors Managed</div></div>",
        [("stated", 900, 900, "Doors Managed")],
    ),
    ("units_managed", "<div><span>0</span><div>Doors Managed</div></div>", []),
    ("units_managed", "<p>Our team manages a 300-unit complex.</p>", []),
    ("units_managed", "<p>We manage repairs for 300 unit complexes.</p>", []),
    (
        "units_managed",
        "<p>We've managed more than 5,000 homes since we opened.</p>",
        [("past", 5000, None, "homes")],
    ),
    (
        "units_managed",
        "<p>Our plan is to manage 2,000 units by 2090.</p>",
        [("planned", 2000, 2000, "units")],
    ),
    ("units_managed", "<p>We have 40 storage units and one gate.</p>", []),
    (
        "trucks",
        "<p>Today we run 45 late-model box trucks across Ohio.</p>",
        [("stated", 45, 45, "late-model box trucks")],
    ),
    (
        "trucks",
        "<p>Our trucks are clean. We keep a fleet of more than 100.</p>",
        [("stated", 100, None, "fleet of")],
    ),
    ("trucks", "<p>We own a fleet of 30 dumpsters.</p>", []),
    (
        "trucks",
        "<p>We started in 1998 with two trucks and now operate twenty-five trucks.</p>",
        [("stated", 25, 25, "trucks"), ("past", 2, 2, "trucks")],
    ),
    (
        "trucks",
        "<p>We help companies with 50 or more trucks cut fuel costs.</p>",
        [("mentions", 50, None, "trucks")],
    ),
    ("trucks", "<p>Do you run 20 trucks?</p>", [("mentions", 20, 20, "trucks")]),
    (
        "trucks",
        "<p>Our 45 truck drivers love Class 8 trucks, Ram 3500 trucks and 2024 trucks.</p>",
        [],
    ),
    ("trucks", "<p>We own 26-foot trucks, 5-ton trucks and F-150 trucks.</p>", []),
    (
        "trucks",
        "<p>We have one hundred and fifty trucks on the road.</p>",
        [("stated", 150, 150, "trucks")],
    ),
    ("trucks", "<p>We have several hundred trucks and half a dozen vans.</p>", []),
    ("trucks", "<p>We run between 50 and 60 trucks in summer.</p>", [("stated", 50, 60, "trucks")]),
    ("trucks", "<p>We run 2.5 trucks a day on average.</p>", []),
    (
        "trucks",
        "<p>Our crew washed 3,000 trucks and our 12 trucks washed out.</p>",
        [("mentions", 3000, 3000, "trucks"), ("mentions", 12, 12, "trucks")],
    ),
    ("trucks", "<p>Two movers and 1 truck cost $140 per hour.</p>", [("mentions", 1, 1, "truck")]),
    ("trucks", "<p>We don't have 80 trucks.</p>", [("mentions", 80, 80, "trucks")]),
    ("trucks", "<p>With 45 trucks, we can reach you by noon.</p>", [("stated", 45, 45, "trucks")]),
    (
        "locations",
        "<p>Acme now has 12 convenient locations.</p><p>Visit our 3 showrooms.</p>",
        [("stated", 12, 12, "convenient locations"), ("stated", 3, 3, "showrooms")],
    ),
    (
        "locations",
        "<table><tr><th>Branches</th><td>7</td></tr><tr><th>States</th><td>3</td></tr></table>",
        [("stated", 7, 7, "Branches")],
    ),
    ("locations", "<p>The software is used at over 5,000 customer locations.</p>", []),
    (
        "locations",
        "<p>Our crews have installed lights in 300 locations for clients.</p>",
        [("mentions", 300, 300, "locations")],
    ),
    (
        "technicians",
        "<p>Our team of 18 certified HVAC technicians is on call.</p>",
        [("stated", 18, 18, "certified HVAC technicians")],
    ),
    ("technicians", "<p>We are hiring 4 technicians.</p>", [("mentions", 4, 4, "technicians")]),
    (
        "technicians",
        "<p>We send 2 technicians to each home.</p>",
        [("mentions", 2, 2, "technicians")],
    ),
    ("technicians", "<p>Our 5-star technicians answer 24 hours a day.</p>", []),
    ("employees", "<p>Acme employs nearly 300 people.</p>", [("stated", None, 300, "people")]),
    ("employees", "<p>We are a 40-person team in Dayton.</p>", [("stated", 40, 40, "person team")]),
    ("employees", "<p>Our staff of 25 is here to help.</p>", [("stated", 25, 25, "staff of")]),
    (
        "employees",
        "<form><label><input type='radio'> 11-50 employees</label>"
        "<select><option>51-200 employees</option></select></form>",
        [],
    ),
    (
        "employees",
        "<p>Built for businesses with 10 to 500 employees.</p>",
        [("mentions", 10, 500, "employees")],
    ),
    (
        "employees",
        "<blockquote>They look after our 60 employees.</blockquote>"
        "<div class='testimonial-card'><p>We have 70 employees.</p></div>",
        [],
    ),
    (
        "founded",
        "<p>Acme was founded in 1985 by two sisters.</p>",
        [("stated", 1985, 1985, "year")],
    ),
    ("founded", "<footer>Est. 1962</footer>", [("stated", 1962, 1962, "year")]),
    ("founded", "<p>Family owned and operated since 1974.</p>", [("stated", 1974, 1974, "year")]),
    (
        "founded",
        "<p>We have been in business for over 35 years.</p>",
        [("stated", 35, None, "years in business")],
    ),
    (
        "founded",
        "<p>The town of Ridgeton was founded in 1850.</p>",
        [("mentions", 1850, 1850, "year")],
    ),
    (
        "founded",
        "<p>We opened our second location in 2015.</p>",
        [("mentions", 2015, 2015, "year")],
    ),
    ("founded", "<p>BBB accredited since 2010.</p><p>Since 2019 we offer online payments.</p>", []),
    (
        "founded",
        "<p>Our staff has over 90 years of experience.</p><p>&copy; 1999-2026 Acme</p>",
        [],
    ),
    (
        "founded",
        "<script type='application/ld+json'>"
        '{"@graph":[{"@type":"Organization","foundingDate":"1991-05-01"}]}</script>',
        [("stated", 1991, 1991, "year")],
    ),
    (
        "machines",
        "<p>Our shop runs 12 Haas CNC machining centers and 4 Swiss lathes.</p>",
        [("stated", 12, 12, "Haas CNC machining centers"), ("stated", 4, 4, "Swiss lathes")],
    ),
    ("machines", "<p>We offer 5-axis mills, 3 axis mills and a 200 ton press.</p>", []),
]


# One sentence each. A number that is no count of the company is flagged or left out.
_MORE_NUMBERS: list[tuple[str, str, list[tuple[str, int | None, int | None]]]] = [
    ("employees", "Acme employs over 1,100, all in Ohio.", [("stated", 1100, None)]),
    ("employees", "Acme employs over 1,200 people.", [("stated", 1200, None)]),
    ("employees", "50 to 99 employees", [("mentions", 50, 99)]),
    ("employees", "Employees: 85", [("stated", 85, 85)]),
    ("employees", "Each site has 10 employees.", [("mentions", 10, 10)]),
    ("trucks", "In 2010 we had 10 trucks.", [("past", 10, 10)]),
    ("trucks", "We ran 11 trucks in 2011.", [("past", 11, 11)]),
    ("trucks", "One of 200 trucks we saw.", [("mentions", 200, 200)]),
    ("trucks", "We run 45 and 50 trucks.", []),
    ("technicians", "We have trained over 500 technicians.", [("mentions", 500, None)]),
    ("locations", "8 locations to serve you!", [("stated", 8, 8)]),
    ("locations", "Closed 2 locations.", [("mentions", 2, 2)]),
    (
        "locations",
        "Across the valley there are, by a careful count that was made in spring, 12 clinics",
        [("mentions", 12, 12)],
    ),
    ("units_managed", "We manage 1.5 million apartments.", [("stated", 1_500_000, 1_500_000)]),
    ("units_managed", "We manage portfolios of 5 to 50 units.", [("mentions", 5, 50)]),
    ("founded", "Pat has been with us since 2004.", []),
    ("founded", "Year founded: 1979", [("stated", 1979, 1979)]),
    ("founded", "Founded in 2199", []),
    ("machines", "Two 5-axis mills, 6 Haas lathes", [("stated", 2, 2), ("stated", 6, 6)]),
]


_NOTHING: list[tuple[str, int | None, int | None]] = []
# A size, a kind or a rank before the noun is no count.
_SIZES = [
    ("trucks", "Our 2,000 Gallon Pump Trucks are ready."),
    ("trucks", "Our 26 Foot Trucks are clean."),
    ("trucks", "Our 10 Yard Dump Trucks"),
    ("trucks", "Our 48 State Trucks"),
    ("trucks", "Our 10 Wheel Trucks are ready."),
    ("trucks", "Our 15 passenger vans are new."),
    ("trucks", "Our 45 Drivers and Trucks are ready."),
    ("units_managed", "We manage 2 Bedroom Apartments in Dallas."),
    ("units_managed", "We manage 1 & 2 Bedroom Apartments."),
    ("machines", "300 Ton Press Brakes"),
    ("machines", "5 Axis Machines"),
    ("technicians", "We offer 24 Hour Technicians."),
    ("locations", "Our Top 10 Dallas Locations are listed here."),
]
_MORE_NUMBERS += [(topic, line, _NOTHING) for topic, line in _SIZES]
# Numbers in words, with a dot, with a space or with a hyphen.
_MORE_NUMBERS += [
    ("units_managed", "We manage two thousand five hundred units.", [("stated", 2500, 2500)]),
    ("units_managed", "We manage twenty-one hundred doors.", [("stated", 2100, 2100)]),
    ("units_managed", "We manage three hundred and fifty units.", [("stated", 350, 350)]),
    (
        "employees",
        "Our company employs one thousand two hundred fifty people.",
        [("stated", 1250, 1250)],
    ),
    ("trucks", "We run two hundred thousand trucks.", [("stated", 200_000, 200_000)]),
    ("trucks", "We have two dozen trucks.", [("stated", 24, 24)]),
    ("locations", "We have ten to twelve offices.", [("stated", 10, 12)]),
    ("employees", "We have 1\u00a0200 employees worldwide.", [("stated", 1200, 1200)]),
    ("employees", "We have 1.000 employees worldwide.", [("stated", 1000, 1000)]),
    ("employees", "We have over 2.000 employees worldwide.", [("stated", 2000, None)]),
    ("employees", "We have 1 200 employees worldwide.", [("mentions", None, None)]),
    ("trucks", "We run a 45-truck fleet.", [("stated", 45, 45)]),
    ("trucks", "Our 45-truck fleet covers the state.", [("stated", 45, 45)]),
    ("units_managed", "We own a 300-unit portfolio.", [("stated", 300, 300)]),
    ("trucks", "Our trucks number 45.", [("stated", 45, 45)]),
    ("employees", "Our staff has grown to 45.", [("stated", 45, 45)]),
    ("trucks", "Our fleet grew from 12 to 45 trucks.", [("stated", 45, 45)]),
    ("trucks", "We operate a fleet of 45 late model Kenworth trucks.", [("stated", 45, 45)]),
    ("trucks", "Over 60 Kenworth and Peterbilt tractors", [("stated", 60, None)]),
    ("units_managed", "We look after 850 homes.", [("stated", 850, 850)]),
    ("units_managed", "We care for 850 vacation homes.", [("stated", 850, 850)]),
    (
        "units_managed",
        "We manage over 1,500 multi-family and commercial units.",
        [("stated", 1500, None)],
    ),
    ("machines", "(3) Okuma lathes", [("stated", 3, 3)]),
    ("machines", "Lathes (3) Mills (2)", _NOTHING),
    ("trucks", "Fleet size: 45", [("stated", 45, 45)]),
    ("employees", "Employees: 50-200", [("stated", 50, 200)]),
]
# Only a verb of having makes a number the company's own.
_NOT_KEPT = [
    ("trucks", "We service 3,000 vehicles a year.", 3000),
    ("trucks", "We wash 200 trucks a day.", 200),
    ("trucks", "We inspect 200 trucks for the city.", 200),
    ("trucks", "We are proud to service 3,000 vehicles.", 3000),
    ("trucks", "We have 300 trucks in stock.", 300),
    ("trucks", "We have 300 vehicles for sale.", 300),
    ("trucks", "We run 2 trucks per job.", 2),
    ("trucks", "Our platform tracks 45,000 vehicles.", 45_000),
    ("trucks", "We serve carriers with 45 trucks.", 45),
    ("trucks", "We clean a fleet of 45 trucks for the city.", 45),
    ("locations", "We clean 300 offices every night.", 300),
    ("locations", "We protect 500 locations across Ohio.", 500),
    ("locations", "We serve restaurants with 300 locations.", 300),
    ("locations", "We are the exclusive cleaner for 300 offices.", 300),
    ("locations", "Our crews clean stores that have 300 locations.", 300),
    ("locations", "Our salsa is available at 300 stores.", 300),
    ("locations", "Trusted by 1,200 stores", 1200),
    ("locations", "300 stores use our app.", 300),
    ("technicians", "We train 500 technicians a year.", 500),
    ("employees", "We lost 10 employees.", 10),
    ("employees", "We laid off 45 employees.", 45),
    ("trucks", "Globex Freight runs 45 trucks across Ohio.", 45),
    ("trucks", "Globex Freight, 45 trucks", 45),
    ("locations", "Amazon has 1,000 warehouses.", 1000),
    ("locations", "Dallas has 300 restaurants.", 300),
]
_MORE_NUMBERS += [(topic, line, [("mentions", n, n)]) for topic, line, n in _NOT_KEPT]
_KEPT = [
    ("trucks", "We are proud to operate 45 trucks.", 45),
    ("trucks", "We serve Ohio with 45 trucks.", 45),
    ("trucks", "We move freight with a modern fleet of 45 trucks.", 45),
    ("trucks", "We are a family owned moving company with 45 trucks.", 45),
    ("trucks", "The company operates 45 trucks.", 45),
    ("trucks", "45 trucks and 60 drivers", 45),
    ("employees", "We build homes and have 45 employees.", 45),
    ("employees", "Our repair shop has 14 employees.", 14),
    ("locations", "Our 300 employees work hard in our 12 offices.", 12),
    ("locations", "Serving 25 cities from 4 branches.", 4),
    ("locations", "We have expanded to 12 locations.", 12),
]
_MORE_NUMBERS += [(topic, line, [("stated", n, n)]) for topic, line, n in _KEPT]
_YEARS_TOLD = {
    "stated": [
        "In 1987, John founded the company.",
        "In 1987 the company was founded.",
        "Back in 1987, two brothers founded Acme.",
        "We opened our doors in 1987.",
        "We opened in 1987 as a small shop.",
        "Our founder, Pat Example, started the company in 1987.",
        "It all started in 1987.",
        "Our story began in 1987.",
        "Founded by two brothers in 1987, we are still here.",
        "Our Company Was Founded in 1987",
        "Founded in 1987, the family-owned company has grown.",
        "Our roots go back to 1987.",
        "The company dates back to 1987.",
        "Our family has been building homes since 1987.",
        "Since 1987, families have trusted Acme.",
        "Dayton is our home and we have been serving it since 1987.",
    ],
    "mentions": [
        "Our CEO started his career in 1987.",
        "He opened his first restaurant in 1987.",
        "We began offering storage in 1987.",
        "We started using electric trucks in 1987.",
        "Our company started recycling in 1987.",
        "Our building was established in 1987.",
        "Opened in 1987, our Dallas store is the biggest.",
        "In 1987, we opened our second store.",
        "We established ourselves as the leader in 1987.",
        "Globex Freight, founded in 1987, is a customer.",
        "Our client, founded in 1987, needed a mover.",
        "We bought Globex, founded in 1987.",
        "Founded in 1987, the hospital needed new pipes.",
        "Pat has been moving families since 1987.",
        "Our manager Pat has been serving Dayton since 1987.",
        "The church has been serving the community since 1987.",
    ],
}
_MORE_NUMBERS += [
    ("founded", line, [(status, 1987, 1987)])
    for status, told in _YEARS_TOLD.items()
    for line in told
]
_MORE_NUMBERS += [
    (topic, line, [(status, n, n)])
    for topic, status, n, line in [
        ("trucks", "stated", 40, "Our 40 trucks deliver every day."),
        ("trucks", "stated", 40, "We have 40 trucks on the road every day."),
        ("trucks", "mentions", 40, "Our drivers unload 40 trucks every day."),
        ("trucks", "mentions", 8, "8 trucks were stolen from our yard."),
        ("trucks", "mentions", 80, "Our plant keeps the waste of 80 trucks out of landfills."),
        ("trucks", "mentions", 80, "We have taken 80 trucks off the road."),
        ("trucks", "mentions", 90, "Our bodies are mounted on 90 trucks."),
        ("trucks", "mentions", 3, "Our movers will bring 3 trucks to your home."),
        ("trucks", "mentions", 2, "We typically use 2 trucks for a large home."),
        ("trucks", "mentions", 2, "We use 2 trucks for a large home."),
        ("trucks", "mentions", 3, "We usually have 3 trucks on site."),
        ("trucks", "stated", 14, "We have 14 trucks for home moves in Ohio."),
        ("trucks", "planned", 50, "We will soon operate 50 trucks."),
        ("trucks", "mentions", 26, "26 trucks available near you"),
        ("trucks", "mentions", 2, "2 trucks and 4 movers for a 5 bedroom house"),
        ("units_managed", "stated", 3500, "We provide property management for 3,500 homes."),
        ("units_managed", "stated", 45, "We manage 45 communities in Ohio."),
        ("units_managed", "mentions", 25, "We manage a community with 25 homes."),
        ("units_managed", "mentions", 1200, "We manage pest control at 1,200 apartments."),
        ("locations", "mentions", 200, "Our beer is served in 200 restaurants."),
        ("employees", "mentions", 95, "A firm with 95 employees must file the form."),
        ("employees", "stated", 95, "Acme, with its 95 employees, is a leader."),
        ("machines", "stated", 22, "Our 60,000 square foot facility houses 22 CNC machines."),
        ("machines", "stated", 8, "Equipped with 8 CNC lathes, we turn parts fast."),
        ("machines", "stated", 4, "4x Haas Mills"),
        ("machines", "stated", 4, "4 - Haas VF-2 Mills"),
    ]
]
_MORE_NUMBERS += [("machines", "3 - Our Machines", _NOTHING)]
_MORE_NUMBERS += [
    ("units_managed", "We manage properties with 20 units or more.", [("mentions", 20, None)]),
    ("trucks", "We run 20 trucks or fewer.", [("stated", None, 20)]),
    ("trucks", "We have 20-plus trucks.", [("stated", 20, None)]),
    ("trucks", "We run 15 up to 25 trucks.", [("stated", 15, 25)]),
    ("trucks", "We have 12 trucks and more on the way.", [("stated", 12, 12)]),
    ("customers_served", "Our clients own 310 homes.", [("mentions", 310, 310)]),
]


@pytest.mark.parametrize(("topic", "line", "rows"), _MORE_NUMBERS)
async def test_more_numbers(
    settings: Settings, topic: str, line: str, rows: list[tuple[str, int | None, int | None]]
) -> None:
    found = await claims(settings, f"<p>{line}</p>", topic)
    assert [(r["status"], r["low"], r["high"]) for r in found] == rows
    assert all(r["quote"] == line for r in found)


@pytest.mark.parametrize(("topic", "body", "rows"), _STATED)
async def test_numbers(settings: Settings, topic: str, body: str, rows: list[Row]) -> None:
    found = await claims(settings, body, topic)
    assert [(r["status"], r["low"], r["high"], r["unit"]) for r in found] == rows
    seen = " ".join(re.sub(r"<[^>]+>", " ", body).split())
    for row in found:
        if row["found_in"] == "page text":
            assert (
                row["quote"].replace("+", " +").replace("  ", " ") in seen or row["quote"] in seen
            )
        assert (row["status_reason"] is None) == (row["status"] == "stated")


_LAYOUTS: list[tuple[str, str, list[tuple[str, str, int | None]]]] = [
    (
        "two sizes in a price list",
        "<ul><li>10 employees</li><li>50 employees</li></ul>",
        [("employees", "mentions", 10), ("employees", "mentions", 50)],
    ),
    ("a limit", "<p>Up to 25 employees</p>", [("employees", "mentions", None)]),
    (
        "beside a price",
        "<div><p>25 employees</p><p>$49 per month</p></div>",
        [("employees", "mentions", 25)],
    ),
    (
        "testimonial of a page builder",
        "<div class='et_pb_module et_pb_testimonial et_pb_testimonial_0'>"
        "<p>Acme moved our 300 employees. We have 12 offices.</p></div>",
        [],
    ),
    ("review card", "<div class='review-card'>Our 300 employees love it.</div>", []),
    ("review id", "<p id='customerReviews'>Our 300 employees love it.</p>", []),
    (
        "preview is no review",
        "<div class='preview'>We run 45 trucks.</div>",
        [("trucks", "stated", 45)],
    ),
    (
        "quotation",
        "<p>&ldquo;Great work. We run 45 trucks and Acme keeps them going.&rdquo; Pat Doe</p>",
        [("trucks", "mentions", 45)],
    ),
    (
        "a nickname is no quotation",
        '<p>Known as "the green team" we run 45 trucks.</p>',
        [("trucks", "stated", 45)],
    ),
    ("footnote", "<p>We have 45<sup>1</sup> trucks<sup>*</sup>.</p>", [("trucks", "stated", 45)]),
    ("raised plus", "<p>We have 45<sup>+</sup> trucks.</p>", [("trucks", "stated", 45)]),
    (
        "labels first and a text behind",
        "<div><h3>Trucks</h3><h3>45</h3><h3>Employees</h3><h3>300</h3>"
        "<p>We are proud of the people who make every day better.</p></div>",
        [("trucks", "stated", 45), ("employees", "stated", 300)],
    ),
    (
        "number and label in one line of code",
        "<div><span>45</span><span>Trucks</span></div>"
        "<div><span data-count='300'>0</span><span>Employees</span></div>",
        [("trucks", "stated", 45), ("employees", "stated", 300)],
    ),
    (
        "heading and numbers first",
        "<div><h2>At a glance</h2><b>45</b><p>Trucks</p><b>300</b><p>Employees</p></div>",
        [("trucks", "stated", 45), ("employees", "stated", 300)],
    ),
    (
        "both ways",
        "<div><p>Trucks</p><p>45</p><p>Employees</p><p>300</p><p>Locations</p></div>",
        [],
    ),
    (
        "table with a quantity",
        "<table><tr><th>Machine</th><th>Qty</th></tr><tr><td>Haas VF-2 mill</td><td>4</td></tr>"
        "</table>",
        [("machines", "stated", 4)],
    ),
    (
        "table with a size",
        "<table><tr><th>Machine</th><th>Tonnage</th></tr><tr><td>Press brakes</td><td>100</td>"
        "</tr></table>",
        [],
    ),
]


@pytest.mark.parametrize(
    ("body", "rows"), [case[1:] for case in _LAYOUTS], ids=[case[0] for case in _LAYOUTS]
)
async def test_layouts(
    settings: Settings, body: str, rows: list[tuple[str, str, int | None]]
) -> None:
    data, _ = await ask(settings, page(body), CLAIMS)
    assert [(r["topic"], r["status"], r["low"]) for r in data["claims"]] == rows
    assert all("451" not in r["quote"] for r in data["claims"])


async def test_a_site_name_is_a_whole_word(settings: Settings) -> None:
    head = "<meta property='og:site_name' content='Care'>"
    line = "Medicare covers 300 employees at large firms nationwide in every state we know."
    [row] = await claims(settings, f"<p>{line}</p>", "employees", head=head)
    assert row["status"] == "mentions"
    [row] = await claims(settings, "<p>Care has 300 employees.</p>", "employees", head=head)
    assert row["status"] == "stated"
    title = "Acme Property Partners | Boise"
    line = "<p>Acme Property Partners has 300 employees.</p>"
    [row] = await claims(settings, line, "employees", title=title)
    assert row["status"] == "stated"


async def test_a_page_about_press_brakes_is_no_press_page(settings: Settings) -> None:
    site = {
        "/": page("", nav=link("/press-brakes", "Press Brake Equipment") + link("/press", "Press")),
        "/press-brakes": page("<p>We have 12 press brakes.</p>"),
    }
    data, web = await ask(settings, site, CLAIMS, topics=["machines"])
    assert data["claims"][0]["low"] == 12
    assert web.asked[1:] == ["acme.example/press-brakes"]


_OWN_WORDS = {
    "certified": [
        "We are SQF certified.",
        "We operate an SQF certified bakery in Boise.",
        "We have an SQF certified quality system.",
        "Our customers rely on our SQF certified process.",
        "We are certified by NSF to SQF Edition 9.",
        "The plant is SQF certified.",
        "Our SQF certificate is valid until 2090.",
        "We are SQF certified with the goal of zero defects.",
        "We are BRCGS certified and are SQF certified.",
        "Family owned and SQF certified.",
        "Sauces since 1985, SQF certified",
        "Acme, an SQF certified bakery, makes bread.",
        "Our certifications include SQF.",
        "Our 40,000 square foot SQF certified plant makes sauce.",
        "Acme achieves SQF certification",
        "Our plant passed its SQF audit and is SQF certified.",
        "We hold SQF certification for all plants.",
    ],
    "mentions": [
        "An SQF certified plant must keep records.",
        "Look for a plant that is SQF certified.",
        "Benefits of SQF certified plants",
        "Not all plants are SQF certified.",
        "Globex, an SQF certified firm, joined us.",
        "Our chef is SQF certified.",
        "Our sister company is SQF certified.",
        "We are the leader in SQF compliance automation.",
        "SQF certified ingredients",
        "We buy only from SQF certified suppliers.",
        "We source from SQF certified manufacturers.",
        "We use SQF certified cold stores.",
        "We serve SQF certified customers.",
        "Our products are made by SQF certified partners.",
        "Our ingredients come from SQF certified facilities.",
        "We make parts for SQF certified shops.",
        "We store goods in SQF certified warehouses.",
        "We sell SQF certified sauces.",
        "We have SQF certified staff.",
        "We employ certified SQF practitioners.",
        "Our auditors are SQF certified.",
        "We offer SQF certified training.",
        "Globex Foods is SQF certified.",
        '"We are SQF certified and Acme helped us."',
    ],
    "not_certified": [
        "We were SQF certified until 2019.",
        "We used to be SQF certified.",
        "We were previously SQF certified.",
        "Our SQF certification was withdrawn in 2020.",
        "We let our SQF certification go in 2020.",
        "We dropped our SQF certification.",
    ],
    "pursuing": [
        "BRCGS certified, SQF pending.",
        "SQF certification coming in 2090.",
        "SQF certification pending",
        "We will be SQF certified by 2090.",
    ],
}


@pytest.mark.parametrize(
    ("line", "status"), [(line, status) for status, told in _OWN_WORDS.items() for line in told]
)
async def test_whose_certificate(settings: Settings, line: str, status: str) -> None:
    found = {r["standard"]: r for r in await claims(settings, f"<p>{line}</p>", "food_safety")}
    assert found["SQF"]["status"] == status
    assert (found["SQF"]["status_reason"] is None) == (status in ("certified", "pursuing"))
    if "BRCGS" in found:
        assert found["BRCGS"]["status"] == "certified"


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("HIPAA Compliance", "mentions"),
        ("HIPAA compliance services", "mentions"),
        ("Our HIPAA compliance software is easy.", "mentions"),
        ("Our HIPAA compliance program is strong.", "compliant"),
        ("We are in compliance with HIPAA.", "compliant"),
        ("Our payment processor is HIPAA compliant.", "mentions"),
        ("Acme is a HIPAA registered provider organization.", "mentions"),
        ("We are registered with the State Office under HIPAA.", "registered"),
    ],
)
async def test_what_is_sold_is_not_held(settings: Settings, line: str, status: str) -> None:
    [row] = await claims(settings, f"<p>{line}</p>", "security_compliance")
    assert row["status"] == status


async def test_a_registered_mark_hides_nothing(settings: Settings) -> None:
    line = "We are SOC 2® Type II certified."
    [row] = await claims(settings, f"<p>{line}</p>", "security_compliance")
    assert (row["status"], row["standard"], row["quote"]) == ("certified", "SOC 2 Type II", line)


@pytest.mark.parametrize(
    ("value", "status", "low", "high", "bound"),
    [
        ("50-200", "stated", 50, 200, "range"),
        ({"value": "51-200"}, "stated", 51, 200, "range"),
        ("1,200", "stated", 1200, 1200, "exact"),
        ("45+", "stated", 45, None, "at least"),
        ([{"value": 12}], "stated", 12, 12, "exact"),
        ({"minValue": 50}, "stated", 50, None, "at least"),
        ({"maxValue": 50}, "stated", None, 50, "at most or nearly"),
        ("about 9 crews", "mentions", None, None, None),
    ],
)
async def test_staff_size_in_page_data(
    settings: Settings, value: Any, status: str, low: int, high: int, bound: str
) -> None:
    data = json.dumps({"@type": "Organization", "numberOfEmployees": value})
    body = f"<script type='application/ld+json'>{data}</script>"
    [row] = await claims(settings, body, "employees")
    assert (row["status"], row["low"], row["high"], row["bound"]) == (status, low, high, bound)


async def test_page_data_of_another_company(settings: Settings) -> None:
    graph = [
        {"@type": "Organization", "name": "Acme Movers LLC", "numberOfEmployees": 45},
        {
            "@type": "Organization",
            "name": "Globex Hosting",
            "numberOfEmployees": 9000,
            "foundingDate": "1901",
        },
        {"@type": "Organization", "numberOfEmployees": {"value": 0}},
    ]
    body = f"<script type='application/ld+json'>{json.dumps({'@graph': graph})}</script>"
    data, _ = await ask(settings, page(body), CLAIMS)
    own, *others = data["claims"]
    assert (own["status"], own["low"]) == ("stated", 45)
    assert {(r["topic"], r["status"]) for r in others} == {
        ("employees", "mentions"),
        ("founded", "mentions"),
    }
    assert all("Globex Hosting" in r["quote"] for r in others)


_STANDARD_CASES: list[tuple[str, str, list[tuple[str, str]]]] = [
    (
        "aerospace_quality",
        "<p>We are ISO 9001:2015 certified and AS9100 compliant.</p>",
        [("AS9100", "compliant"), ("ISO 9001:2015", "certified")],
    ),
    (
        "aerospace_quality",
        "<p>Acme is certified to ISO 9001 and AS9100D.</p>",
        [("AS9100D", "certified"), ("ISO 9001", "certified")],
    ),
    (
        "aerospace_quality",
        "<p>We are ISO 9001 certified and currently pursuing AS9100.</p>",
        [("AS9100", "pursuing"), ("ISO 9001", "certified")],
    ),
    ("aerospace_quality", "<p>Our suppliers are AS9100 certified.</p>", [("AS9100", "mentions")]),
    ("aerospace_quality", "<p>We are not AS9100 certified.</p>", [("AS9100", "not_certified")]),
    (
        "aerospace_quality",
        "<p>We are not only ISO 9001 certified but also ITAR registered.</p>",
        [("ISO 9001", "certified"), ("ITAR", "registered")],
    ),
    ("aerospace_quality", "<h2>AS9100 Certification</h2>", [("AS9100", "mentions")]),
    ("aerospace_quality", "<p>Need an ISO 9001 certified shop?</p>", [("ISO 9001", "mentions")]),
    ("aerospace_quality", "<img src='/a.png' alt='Nadcap accredited'>", [("Nadcap", "mentions")]),
    (
        "aerospace_quality",
        "<p>We hold AS9100D certification, certificate no. ABC-12345.</p>",
        [("AS9100D", "certified")],
    ),
    ("food_safety", "<p>Our plant is SQF certified.</p>", [("SQF", "certified")]),
    (
        "food_safety",
        "<p>The new plant has 10,000 SQF of space and an SQF office.</p>",
        [("SQF", "mentions")],
    ),
    ("food_safety", "<p>Our co-packers are SQF certified.</p>", [("SQF", "mentions")]),
    ("aerospace_quality", "<p>Our AS9100 certificate expired.</p>", [("AS9100", "not_certified")]),
    ("food_safety", "<p>BRC Realty uses IFS software.</p>", []),
    ("food_safety", "<p>Every line follows a HACCP plan.</p>", [("HACCP", "mentions")]),
    (
        "security_compliance",
        "<p>We completed our SOC 2 Type II audit in May.</p>",
        [("SOC 2 Type II", "audited")],
    ),
    (
        "security_compliance",
        "<p>Data is hosted in SOC 2 certified data centers.</p>",
        [("SOC 2", "mentions")],
    ),
    (
        "security_compliance",
        "<p>Acme is HIPAA compliant.</p><p>We help you get SOC 2 certified.</p>",
        [("HIPAA", "compliant"), ("SOC 2", "mentions")],
    ),
    (
        "security_compliance",
        "<p>We expect to be ISO/IEC 27001 certified by 2027.</p>",
        [("ISO/IEC 27001", "pursuing")],
    ),
]


@pytest.mark.parametrize(("topic", "body", "rows"), _STANDARD_CASES)
async def test_standards(
    settings: Settings, topic: str, body: str, rows: list[tuple[str, str]]
) -> None:
    found = await claims(settings, body, topic)
    assert sorted((r["standard"], r["status"]) for r in found) == rows
    assert all(r["low"] is None and r["high"] is None for r in found)
    if "ABC-12345" in body:
        assert found[0]["certificate_number"] == "ABC-12345"


async def test_claims_pages_topics_and_quotes(settings: Settings) -> None:
    long = "We make parts for many trades, " + "and we care about each of them, " * 25
    site = {
        "/": page(
            "<div class='row'><div><b>45</b><p>Trucks</p></div>"
            "<div><b>120</b><p>Employees</p></div>"
            f"</div><p>{long} and we run 9 lathes in one hall.</p>",
            nav=link("/about-us", "About")
            + link("/quality", "Quality")
            + link("/iso.pdf", "Quality"),
            head="<meta property='og:site_name' content='Acme Gears'>",
        ),
        "/about-us": page("<p>Acme Gears employs 120 people. Acme Gears was founded in 1985.</p>"),
        "/quality": page("<p>We are AS9100 certified.</p>"),
    }
    data, _ = await ask(settings, site, CLAIMS)
    assert data["status"] == "found"
    assert data["all_relevant_pages_read"] is False
    assert data["pages_not_read"] == [{"url": "https://acme.example/iso.pdf", "reason": "document"}]
    assert data["topics"]["trucks"] == data["topics"]["founded"] == "stated"
    assert data["topics"]["aerospace_quality"] == "certified"
    assert data["topics"]["locations"] == "not_stated_on_pages_read"
    rows = {(r["topic"], r["quote"][:20]): r for r in data["claims"]}
    assert rows["trucks", "45 Trucks"]["low"] == 45
    assert rows["employees", "120 Employees"]["page_url"] == "https://acme.example/"
    assert rows["employees", "Acme Gears employs 1"]["page_url"] == "https://acme.example/about-us"
    lathes = next(r for r in data["claims"] if r["topic"] == "machines")
    assert lathes["quote_is_cut"] and "9 lathes" in lathes["quote"] and len(lathes["quote"]) < 600
    assert all(re.match(r"20\d\d-\d\d-\d\dT", r["read_at"]) for r in data["claims"])
    data, _ = await ask(settings, site, CLAIMS, limit=2)
    assert len(data["claims"]) == 2 and data["claims_total"] > 2
    assert "2 are shown" in " ".join(data["notes"])


_START = [
    ("Since 1883, Acme has led the trade in ways like this.", "stated"),
    ("Since 1957, we\u2019ve supported the growth of more than 3,000 member firms.", "stated"),
    ("Since 2019, we have been carbon neutral.", None),
    ("We have been members since 2019.", None),
    ("We have not raised prices since 2019.", None),
    ("Our foreman has been in business for 25 years.", "mentions"),
    ("We are a proud member of the trade club since 2018.", None),
    ("Chamber member since 2018, serving all.", None),
    ("Acme was created in 2002 to help travelers.", "stated"),
    ("A newsletter was created in 1988.", "mentions"),
    ("The Allied Crate Makers Exchange (ACME) was founded in 1884 to help the trade.", "stated"),
    ("Founded in 1986, Allied Crate Makers Exchange is the largest group here.", "stated"),
    ("Founded in 2007, Globex began with one van.", "mentions"),
    ("Founded in 2002, globeX is a leader in its town.", "mentions"),
    ("Founded in 1969, Birch Holdings is a carrier.", "stated"),
]


@pytest.mark.parametrize(("line", "status"), _START)
async def test_whose_start(settings: Settings, line: str, status: str | None) -> None:
    body = f"<p>{line}</p><p>Copyright \u00a9 2026 Birch Holdings, Inc. All rights reserved.</p>"
    found = await claims(settings, body, "founded")
    assert [row["status"] for row in found] == ([status] if status else [])


async def test_a_directory_speaks_for_others(settings: Settings) -> None:
    body = (
        "<p>Founded in 2007, Globex began with one van.</p>"
        "<p>Founded in 2002, Initech is a leader.</p>"
        "<p>Umbra Movers is a carrier founded in 1988.</p>"
        "<p>Since 2003, our team of 410 people has helped companies.</p>"
        "<p>Founded in 2009 and named a winner by Acme, we run 45 trucks.</p>"
        "<p>Acme was founded in 2015.</p>"
    )
    topics = ["founded", "employees", "trucks"]
    years = "".join(f"<p>{t}</p>" for t in ("Since 1990.", "Founded in 1994.", "Est. 1991."))
    years += "<p>Umbra Movers, founded in 2004, works here.</p><p>We run 45 trucks.</p>"
    data, _ = await ask(settings, page(years), CLAIMS, topics=topics)
    assert {r["status"] for r in data["claims"]} == {"mentions"}
    data, _ = await ask(settings, page(body), CLAIMS, topics=topics)
    stated = [r["low"] for r in data["claims"] if r["status"] == "stated"]
    assert stated == [2015]
    assert data["topics"] == {"founded": "stated", "employees": "mentions", "trucks": "mentions"}


@pytest.mark.parametrize(
    "line",
    [
        "Get CMMC certified",
        "There is a lot at stake for organizations seeking CMMC certification.",
        "To begin, start by pursuing your CMMC certification.",
        "CMMC Certified Assessor (CCA)",
        "A candidate preparing for CMMC cannot take part.",
        "Soon all of them will be handed a long list of papers, a new card, a badge, a pen and a "
        "place in the CMMC list.",
    ],
)
async def test_a_certificate_for_others(settings: Settings, line: str) -> None:
    found = await claims(settings, f"<p>{line}</p>", "security_compliance")
    assert [row["status"] for row in found] == ["mentions"]


async def test_mentions_do_not_crowd_out_statements(settings: Settings) -> None:
    lines = "".join(f"<p>CMMC part {n}</p>" for n in "abcdefgh")
    body = f"{lines}<p>We are SOC 2 certified.</p>"
    data, _ = await ask(settings, page(body), CLAIMS, limit=1)
    assert [r["standard"] for r in data["claims"]] == ["SOC 2"]
    assert data["claims_total"] == 7
    assert "10 more mentions" in " ".join(data["notes"])


async def test_best_status_leads_its_topic(settings: Settings) -> None:
    body = "<p>In 2010 we had 10 trucks.</p><p>Your 9 trucks.</p><p>We run 45 trucks.</p>"
    data, _ = await ask(settings, page(body), CLAIMS, topics=["trucks"])
    assert [r["status"] for r in data["claims"]] == ["stated", "past", "mentions"]
    assert data["topics"] == {"trucks": "stated"}
    data, _ = await ask(
        settings, page("<p>We are pursuing SQF.</p>"), CLAIMS, topics=["food_safety"]
    )
    assert data["topics"] == {"food_safety": "pursuing"} and data["status"] == "found"


async def test_claims_none_found(settings: Settings) -> None:
    data, _ = await ask(settings, page("<p>We sell lamps.</p>"), CLAIMS, topics=["trucks"])
    assert data["status"] == "no_statement_found" and data["claims"] == []
    data, _ = await ask(settings, page("<p>Your 9 trucks.</p>"), CLAIMS, topics=["trucks"])
    assert data["status"] == "no_statement_found"
    assert data["topics"] == {"trucks": "mentions"}


async def test_old_encoding_and_structured_staff(settings: Settings) -> None:
    ld = json.dumps(
        [{"@type": "LocalBusiness", "numberOfEmployees": {"minValue": 11, "maxValue": 50}}]
    )
    body = page(
        f"<p>Le café Zoé a 3 employees.</p><script type='application/ld+json'>{ld}</script>"
    )
    reply = Reply(
        200,
        content=body.replace("utf-8", "windows-1252").encode("windows-1252"),
        headers={"content-type": "text/html"},
    )
    data, _ = await ask(settings, {"/": reply}, CLAIMS, topics=["employees"])
    staff, sentence = data["claims"]
    assert sentence["quote"] == "Le café Zoé a 3 employees."
    assert (staff["low"], staff["high"], staff["found_in"]) == (11, 50, "structured data")


# --- the list of products


async def test_signatures(settings: Settings) -> None:
    adapter = adapter_for(Web({}), settings)

    async def signs(**options: Any) -> dict[str, Any]:
        return (await call_adapter(adapter, SIGNS, options)).data

    data = await signs(limit=400)
    assert data["recognised_total"] >= 180 and data["not_recognised_total"] >= 60
    assert len(data["products"]) == data["recognised_total"] + data["not_recognised_total"]
    data = await signs(query="app folio")
    assert [p["product"] for p in data["products"]] == ["AppFolio Property Manager"]
    assert data["products"][0]["addresses"][0].startswith("{account}.appfolio.com/connect")
    data = await signs(query="Procore")
    assert data["status"] == "not_covered" and data["products"][0]["recognised"] is False
    data = await signs(query="Zorbware")
    assert data["products"] == [] and "not on the list" not in data["notes"][0]
    assert "No product of that name" in data["notes"][0]
    data = await signs(category="flight_school", limit=3)
    assert len(data["products"]) == 3 and "3 are shown" in data["notes"][-1]


def test_signature_file_is_sound() -> None:
    names = [p["product"] for p in company_sites._PRODUCTS]
    assert len(names) == len(set(names))
    for product in company_sites._PRODUCTS:
        assert product["rules"] and product["proof"] and product["caution"].endswith(".")
        assert product["category"] in company_sites.Category.__args__
    text = json.dumps([company_sites._SIGNS, company_sites._REASONS], ensure_ascii=False)
    assert "\u2014" not in text and "; " not in text


@pytest.mark.parametrize(
    "options",
    [
        {"domain": "not a site"},
        {"domain": "127.0.0.1"},
        {"domain": "https://[::1]/"},
        {"domain": "localhost"},
        {"domain": "pat@example.org"},
        {"domain": "facebook.com/acme"},
        {"domain": "acme.example", "max_pages": 7},
        {"domain": "acme.example", "max_pages": 0},
        {"domain": "acme.example", "category": "shoes"},
        {"domain": "acme.example", "extra": 1},
    ],
)
async def test_bad_options(settings: Settings, options: dict[str, Any]) -> None:
    web = Web({})
    with pytest.raises(ValidationError):
        await call_adapter(adapter_for(web, settings), SOFTWARE, options)
    assert web.asked == []


async def test_a_full_address_is_accepted(settings: Settings) -> None:
    web = Web({"www.acme.example": {"/": page("")}})
    result = await call_adapter(
        adapter_for(web, settings), SOFTWARE, {"domain": "https://WWW.Acme.example/about?x=1"}
    )
    assert result.data["domain"] == "www.acme.example"


# --- wording and layouts met on real websites, with made-up companies

_REAL_NUMBERS = [
    # A bare US names a country and not the company.
    ("trucks", "Shops across the US run 45 trucks or more.", "mentions", 45),
    ("trucks", "Call us, we run 45 trucks.", "stated", 45),
    ("locations", "With over 200 locations nationwide you can find the right crew.", "stated", 200),
    ("locations", "With over 200 locations, you can find savings hard to track.", "mentions", 200),
    ("locations", "Our movers, based at over 200 locations, protect your goods.", "stated", 200),
    ("locations", "Our kiosks are located in 300 stores.", "mentions", 300),
    ("locations", "Our customers, based at over 200 locations, trust us.", "mentions", 200),
    (
        "locations",
        "We\u2019ve grown to become one of the nation\u2019s largest moving and storage companies "
        "with 150 locations throughout the country.",
        "stated",
        150,
    ),
    (
        "locations",
        "We are proud to serve one of the largest companies with 150 locations.",
        "mentions",
        150,
    ),
    ("locations", "We have 200 landfills in the USA.", "stated", 200),
    ("locations", "We have 90 recycling facilities.", "stated", 90),
    (
        "units_managed",
        "Acme is Ohio\u2019s #1 vacation rental partner, providing expert care to more than "
        "40,000 vacation homes.",
        "stated",
        40000,
    ),
    (
        "employees",
        "Whether part of our IT team or our traffic group, Acme\u2019s base is comprised of more "
        "than a hundred employees.",
        "stated",
        100,
    ),
    ("trucks", "Whether you own 3 trucks or more, we can help.", "mentions", 3),
    ("trucks", "If you have one move or ten, our 45 trucks are ready.", "stated", 45),
    (
        "employees",
        "Founded by two brothers in 1891, Acme began operations in Dayton, Ohio, with just three "
        "horse-drawn vans and twelve employees.",
        "past",
        12,
    ),
    # Guards and cleaners stand at the sites of customers.
    ("locations", "Our cleaners are stationed at 300 facilities.", "mentions", 300),
    ("locations", "We are located inside 300 stores nationwide.", "mentions", 300),
    ("locations", "Acme is one of the suppliers to companies with 150 locations.", "mentions", 150),
    (
        "locations",
        "Acme is a dealer for its partner, Birch, a chain with 45 stores.",
        "mentions",
        45,
    ),
    ("locations", "Acme is your moving partner, with 45 locations.", "stated", 45),
    (
        "locations",
        "With 5,000 branches in the shared network, you can find a branch near you.",
        "mentions",
        5000,
    ),
    ("employees", "With 45 employees, you can find the right office for you.", "mentions", 45),
    ("units_managed", "We provide pest management services to 45 communities.", "mentions", 45),
    ("units_managed", "Our crews provide tree care for 45 communities.", "mentions", 45),
    ("units_managed", "We provide HOA management services to 45 communities.", "stated", 45),
    ("units_managed", "45 properties owned and operated by our members", "mentions", 45),
    ("units_managed", "1,200 units managed by Acme", "stated", 1200),
    # The size of a firm today may follow the year of its start.
    ("employees", "Founded in 1950, Acme has 12 offices and 200 employees.", "stated", 200),
    (
        "employees",
        "Established in 1950, Acme is a family firm with 12 offices and 200 employees.",
        "stated",
        200,
    ),
    (
        "employees",
        "Founded in 1950, with 12 offices and 200 employees, Acme serves Ohio.",
        "mentions",
        200,
    ),
    ("employees", "Founded in 1950 with 12 trucks and 30 employees, Acme grew.", "past", 30),
    ("employees", "Acme began as a small shop that had 12 trucks and 30 employees.", "past", 30),
]


@pytest.mark.parametrize(("topic", "line", "status", "count"), _REAL_NUMBERS)
async def test_real_wording_of_numbers(
    settings: Settings, topic: str, line: str, status: str, count: int
) -> None:
    found = await claims(settings, f"<p>{line}</p>", topic)
    assert [(row["status"], row["low"]) for row in found] == [(status, count)]


@pytest.mark.parametrize(
    ("line", "status"),
    [
        ("Through hard work, Acme was born in 2005 and grew at once.", "stated"),
        ("Our founder was born in 1950.", "mentions"),
        ("Walt Acme was born in 1950 in Dayton.", "mentions"),
        ("In 1960, Acme established Acme World, later known as Acme Abroad.", "mentions"),
        ("The Acme family founded Acme in 1950.", "stated"),
        ("In 1960, two brothers established Acme in a barn.", "stated"),
        ("With roots dating back to 1939, see how two firms grew into Acme.", "stated"),
        ("With roots dating back to 1939, the town is proud.", "mentions"),
        ("With roots dating back to 1939, this town is where Acme builds homes.", "mentions"),
        ("With roots dating back to 1720, our town is a great place to live.", "mentions"),
        ("With roots dating back to 1939, our family company serves Ohio.", "stated"),
        ("Since its inception in 1980, Acme has moved families.", "stated"),
        ("We have served Ohio since our founding in 1980.", "stated"),
        ("In 2014, Birch and Cedar combined to form Acme.", "stated"),
        ("Birch and Cedar merged in 2014 to create our company.", "stated"),
    ],
)
async def test_real_wording_of_a_start(settings: Settings, line: str, status: str) -> None:
    found = await claims(settings, f"<p>{line}</p>", "founded")
    assert [row["status"] for row in found] == [status]


@pytest.mark.parametrize(
    "line",
    [
        "Since its inception in 2015, the program has helped many.",
        "Since its inception in 2015, Acme Cares has raised money.",
        "In 2014, Birch and Cedar merged to form Dogwood.",
        "In 2014, two teams combined to form Acme Labs, our research group.",
        "Acme has sponsored the race since its inception in 1980.",
        "Rivals united in 2014 to become the company to beat.",
        "We have helped the Dayton Food Bank since its founding in 1980.",
    ],
)
async def test_the_start_of_something_else(settings: Settings, line: str) -> None:
    assert not await claims(settings, f"<p>{line}</p>", "founded")


async def test_a_plain_founding_line_stands_against_many(settings: Settings) -> None:
    lines = ("Movers since 1980.", "Family owned since 1980.", "Serving Ohio since 1980.")
    body = "".join(f"<p>{line}</p>" for line in (*lines, "Founded in 1975, Acme serves Ohio."))
    found = await claims(settings, body, "founded")
    assert {(row["low"], row["status"]) for row in found} == {(1975, "stated"), (1980, "stated")}


async def test_a_year_given_once_against_many(settings: Settings) -> None:
    lines = ("Moving since 2002", "Acme was founded in 2002.", "We have moved homes since 2002.")
    body = "".join(f"<p>{line}</p>" for line in (*lines, "Since 1947, we've made moving easy."))
    found = await claims(settings, body, "founded")
    assert {(row["low"], row["status"]) for row in found} == {(2002, "stated"), (1947, "mentions")}


async def test_figures_of_managed_homes(settings: Settings) -> None:
    owned = (
        "<div><b>160+</b><p>communities owned and operated</p></div>"
        "<div><b>56,000+</b><p>apartment homes across the US</p></div>"
    )
    found = await claims(settings, owned, "units_managed")
    assert [(r["status"], r["low"]) for r in found] == [("stated", 160), ("stated", 56000)]
    named = "<div><b>38,000+</b><p>Acme homes</p></div>"
    found = await claims(settings, named, "units_managed", title="Acme vacation rentals")
    assert [(r["status"], r["low"]) for r in found] == [("stated", 38000)]
    # A builder has built its homes and a roofer has covered them.
    assert not await claims(settings, named, "units_managed", title="Acme builds")
    for other in ("homes built", "homes under construction", "homes in Dayton"):
        found = await claims(
            settings, owned.replace("apartment homes across the US", other), "units_managed"
        )
        assert [r["low"] for r in found if r["status"] == "stated"] == [160]
    others = owned.replace("owned and operated", "managed by our clients")
    found = await claims(settings, others, "units_managed")
    assert "stated" not in {r["status"] for r in found}
    roofs = owned.replace("communities owned and operated", "years of project management")
    assert not await claims(settings, roofs, "units_managed")


_SITES_TABLE = (
    "<h2>{0}</h2><table><tr><th>Service</th><th>{1}</th><th>ISO 9001:2015</th><th>AS 9100D</th>"
    "<th>ISO 13485</th></tr><tr><td>Milling</td><td>12 Oak Road, Dayton</td><td>\u2714</td>"
    "<td></td><td></td></tr><tr><td>Molding</td><td>9 Elm Road, Dayton</td><td>\u2714</td>"
    "<td>\u2714</td><td></td></tr></table>"
)


async def test_a_table_that_ticks_certificates(settings: Settings) -> None:
    body = _SITES_TABLE.format("Registered Certifications", "Site")
    rows = await claims(settings, body, "aerospace_quality")
    held = {r["standard"]: r["quote"] for r in rows if r["status"] == "certified"}
    assert list(held) == ["ISO 9001:2015", "AS 9100D"]
    assert "9 Elm Road, Dayton" in held["AS 9100D"]
    tables = (
        ("Certifications of our partners", "Site"),
        ("Certifications", "Plan"),
        ("Certifications in progress", "Site"),
        ("Certification roadmap", "Site"),
        ("Certifications we audit", "Site"),
    )
    for words in tables:
        rows = await claims(settings, _SITES_TABLE.format(*words), "aerospace_quality")
        assert {r["status"] for r in rows} == {"mentions"}


async def test_what_a_ticked_column_says(settings: Settings) -> None:
    body = _SITES_TABLE.format("Certifications", "Site")
    itar = await claims(settings, body.replace("AS 9100D", "ITAR"), "aerospace_quality")
    assert {r["status"] for r in itar if r["standard"] == "ITAR"} == {"registered", "mentions"}
    for label in ("AS 9100D training", "AS 9100D (planned)"):
        rows = await claims(settings, body.replace("AS 9100D", label), "aerospace_quality")
        assert "certified" not in {r["status"] for r in rows if r["standard"] == "AS 9100D"}
    firms = body.replace("Service", "Supplier")
    rows = await claims(settings, firms, "aerospace_quality")
    assert {r["status"] for r in rows} == {"mentions"}


async def test_registered_belongs_to_its_own_entry(settings: Settings) -> None:
    body = "<p>ISO 9001:2015 | AS9100D | ITAR Registered</p>"
    rows = await claims(settings, body, "aerospace_quality")
    assert {r["standard"]: r["status"] for r in rows} == {
        "ISO 9001:2015": "mentions",
        "AS9100D": "mentions",
        "ITAR": "registered",
    }


_OFFICES = '{"offices":[{"name":"Dayton","url":"https:\\/\\/birchpm.appfolio.com\\/connect"}]}'


@pytest.mark.parametrize(
    "script",
    [
        f"<script type='application/json'>{_OFFICES}</script>",
        f"<script>self.__next_f.push([1,{json.dumps(_OFFICES)}])</script>",
        f"<script>window.__NUXT__={_OFFICES}</script>",
    ],
)
async def test_portal_addresses_in_page_data(settings: Settings, script: str) -> None:
    data, _ = await ask(settings, page(script))
    assert data["status"] == "found"
    found = data["products"][0]
    assert (found["account"], found["found_as"]) == ("birchpm", "page_data")
    assert found["evidence_url"] == "https://birchpm.appfolio.com/connect"


@pytest.mark.parametrize(
    "script",
    [
        "<script>var known = ['https://birchpm.appfolio.com/connect'];</script>",
        '<script type=\'application/json\'>{"text":"We left AppFolio"}</script>',
        '<script type=\'application/json\'>{"url":"https://www.appfolio.com/"}</script>',
    ],
)
async def test_program_code_is_no_page_data(settings: Settings, script: str) -> None:
    data, _ = await ask(settings, page(script))
    assert data["products"] == []


async def test_a_page_near_the_top_goes_first(settings: Settings) -> None:
    names = ("services/molding/quality", "certificate-of-liability", "water-quality-test", "iso")
    nav = "".join(link(f"/{name}", "See") for name in names)
    topics = ["aerospace_quality"]
    _, web = await ask(settings, page("", nav=nav), CLAIMS, topics=topics)
    # The pages about quality come first and the pages that are left come after them.
    assert web.asked[1:3] == ["acme.example/iso", "acme.example/services/molding/quality"]


# --- bays, aircraft, courts, customers and words asked for


@pytest.mark.parametrize(
    ("topic", "text", "expected"),
    [
        (
            "service_bays",
            "Our shop has 12 service bays and 3 lifts.",
            [("stated", 12), ("stated", 3)],
        ),
        ("service_bays", "24 drive-through bays", [("stated", 24)]),
        ("aircraft", "We operate a fleet of 25 aircraft.", [("stated", 25)]),
        ("aircraft", "We have 12 planes, 2 simulators", [("stated", 12), ("stated", 2)]),
        ("courts", "The club features 14 indoor pickleball courts.", [("stated", 14)]),
        ("customers_served", "We maintain more than 3,400 swimming pools.", [("stated", 3400)]),
        ("customers_served", "Trusted by 500 homeowners", [("stated", 500)]),
        ("customers_served", "Acme cleans 900 pools a week", [("stated", 900)]),
        # A total over the years is not the number of customers today.
        ("customers_served", "We have served over 10,000 customers.", [("past", 10000)]),
        ("customers_served", "10,000+ customers served across Ohio.", [("past", 10000)]),
        ("customers_served", "900+ customers served a week", [("stated", 900)]),
        ("customers_served", "10,000+ happy customers", [("mentions", 10000)]),
        ("customers_served", "We plan to serve 5,000 customers by next year.", [("planned", 5000)]),
        ("customers_served", "Do you have more than 300 customers?", [("mentions", 300)]),
        ("customers_served", "We do not serve 300 customers.", [("mentions", 300)]),
        ("customers_served", "Our network of over 100 members can help.", [("mentions", 100)]),
        ("customers_served", "Homes with 2 pools cost more.", []),
        ("hotels_managed", "Acme manages more than 1,100 hotels.", [("stated", 1100)]),
        ("hotels_managed", "A portfolio of 60 hotels and 8,000 rooms", [("stated", 60)]),
        ("hotels_managed", "We manage a 34-hotel portfolio.", [("stated", 34)]),
        # These hotels belong to others.
        ("hotels_managed", "We provide linens to 300 hotels.", [("mentions", 300)]),
        ("hotels_managed", "We clean 40 hotels.", [("mentions", 40)]),
        ("hotels_managed", "There are 12 hotels near our office.", [("mentions", 12)]),
        ("guest_rooms", "Our hotel has 121 guest rooms and suites.", [("stated", 121)]),
        ("guest_rooms", "Book 2 rooms at our hotel.", [("mentions", 2)]),
        ("guest_rooms", "The house has 3 rooms.", []),
    ],
)
async def test_more_counts(
    settings: Settings, topic: str, text: str, expected: list[tuple[str, int]]
) -> None:
    rows = await claims(settings, f"<p>{text}</p>", topic)
    assert [(r["status"], r["low"]) for r in rows] == expected


async def test_words_asked_for_are_quoted_with_their_page(settings: Settings) -> None:
    site = {
        "/": page(
            "<p>Acme sells fasteners in Ohio.</p>",
            nav="<a href='/news'>News</a><a href='/vending'>Vendor-Managed Inventory</a>",
        ),
        "/vending": page(
            "<h2>Vendor Managed Inventory</h2>"
            "<p>We run vendor-managed inventories for 40 plants in the region.</p>"
        ),
    }
    asked = ["vendor managed inventory", "kitting"]
    data, web = await ask(settings, site, CLAIMS, look_for=asked, max_pages=2)
    # The page named like the asked words is read before others, and no topic is looked for.
    assert "acme.example/vending" in web.asked and data["topics"] == {}
    assert data["status"] == "found" and data["look_for"]["kitting"] == "not_found_on_pages_read"
    first = data["sentences"][0]
    assert first["quote"].startswith("We run vendor-managed inventories")
    assert first["page_url"] == "https://acme.example/vending"
    assert any("does not prove" in note for note in data["notes"])

    data, _ = await ask(
        settings, page("<p>Acme sells fasteners.</p>"), CLAIMS, look_for=["kitting"]
    )
    assert data["status"] == "no_statement_found" and data["sentences"] == []


async def test_a_link_to_a_named_product_counts(settings: Settings) -> None:
    body = "<p>Fly with us.</p><a href='https://go.sample-ware.example/b/7'>Book a plane</a>"
    data, _ = await ask(settings, page(body), CLAIMS, look_for=["Sample Ware"])
    (row,) = data["sentences"]
    assert row["found_in"] == "link address"
    assert row["quote"] == "Book a plane leads to https://go.sample-ware.example/b/7"


async def test_words_asked_for_need_letters(settings: Settings) -> None:
    with pytest.raises(ValidationError, match="three letters"):
        await ask(settings, page(""), CLAIMS, look_for=["a & -"])


# --- wording found on real sites, told here with made-up names and numbers


@pytest.mark.parametrize(
    ("topic", "text", "expected"),
    [
        # Any describing word may stand between the number and what is counted.
        ("units_managed", "We manage 340 beautiful lakefront rental homes.", [("stated", 340)]),
        ("units_managed", "I started with my own and now manage 14+ homes.", [("stated", 14)]),
        ("units_managed", "Managing over 220 apartment units.", [("stated", 220)]),
        ("units_managed", "We care for you, one property at a time.", [("mentions", 1)]),
        ("units_managed", "We manage 2-4 units for 10% of rent.", [("mentions", 2)]),
        ("hotels_managed", "The Group now operates 48 hotels.", [("stated", 48)]),
        ("hotels_managed", "Acme has owned and operated over 60 hotels.", [("past", 60)]),
        ("hotels_managed", "There are 901 hotels in the brand.", [("mentions", 901)]),
        ("hotels_managed", "19 Best Hotels in Midtown", [("mentions", 19)]),
        ("service_bays", "The shop has 24 service bays to serve your needs.", [("stated", 24)]),
        ("aircraft", "Three Aircraft Types, Endless Fun", [("mentions", 3)]),
        ("courts", "Two tennis courts were built in 1931.", [("past", 2)]),
        ("trucks", "One truck, one crew, door to door", [("mentions", 1)]),
        ("locations", "We move you from one location to another.", [("mentions", 1)]),
        ("employees", "A 3-person crew:", [("mentions", 3)]),
        (
            "employees",
            "Despite growing from one truck to 80+ employees, our standard stays the same.",
            [("stated", 80)],
        ),
        (
            "units_managed",
            "With a portfolio of over 2,000 homes managed, we lead.",
            [("stated", 2000)],
        ),
        ("units_managed", "This portfolio encompasses over 3,500 rentals.", [("stated", 3500)]),
        ("trucks", "We founded Acme in 1994 with one truck and a dream.", [("past", 1)]),
        (
            "employees",
            "Acme started as a small shop in 1983 and is now a leader with more than 75 employees.",
            [("stated", 75)],
        ),
        ("locations", "By 2020, Acme had expanded to 50 locations.", [("past", 50)]),
        (
            "locations",
            "With 5 offices to serve customers from the coast to the plains, we are ready.",
            [("stated", 5)],
        ),
        ("aircraft", "Our Part 91 Aircraft Management Program", []),
        ("courts", "The club has 8 indoor and 6 outdoor courts.", [("stated", 6), ("stated", 8)]),
        ("facility_size", "15,000 SQ. FT. FACILITY", [("stated", 15000)]),
        (
            "facility_size",
            "In 1979 we moved to our present location; a 54,000 square foot building.",
            [("stated", 54000)],
        ),
        ("customers_served", "01 Weekly Pool Care", []),
        ("customers_served", "We answer our customers within one business day.", []),
        ("facility_size", "We operate from a 120,000 square foot plant.", [("stated", 120000)]),
        ("facility_size", "Our facility has 45,000 sq. ft. of space.", [("stated", 45000)]),
        ("facility_size", "The 320,000 square foot facility has 17 docks.", [("stated", 320000)]),
        (
            "facility_size",
            "With over 900,000 square feet of space in one city, our facilities are close to you.",
            [("stated", 900000)],
        ),
    ],
)
async def test_counts_as_companies_write_them(
    settings: Settings, topic: str, text: str, expected: list[tuple[str, int]]
) -> None:
    rows = await claims(settings, f"<p>{text}</p>", topic)
    assert [(r["status"], r["low"]) for r in rows] == expected


@pytest.mark.parametrize("loosely", ["hundreds", "thousands", "dozens"])
async def test_a_loose_amount_has_no_number(settings: Settings, loosely: str) -> None:
    [row] = await claims(settings, f"<p>We manage {loosely} of rental homes.</p>", "units_managed")
    assert (row["status"], row["low"], row["high"]) == ("stated", None, None)
    assert row["bound"] == loosely


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("Acme is an agent for Allied Van Lines.", [("stated", "Allied Van Lines")]),
        ("We are an authorized agent of Mayflower Transit.", [("stated", "Mayflower Transit")]),
        ("Atlas Van Lines is a large mover.", []),
    ],
)
async def test_the_van_line_of_a_mover(
    settings: Settings, text: str, expected: list[tuple[str, str]]
) -> None:
    rows = await claims(settings, f"<p>{text}</p>", "van_line_agent")
    assert [(r["status"], r["unit"]) for r in rows if r["status"] == "stated"] == expected


async def test_a_van_line_is_no_agent_of_itself(settings: Settings) -> None:
    text = "All companies who represent United Van Lines give you our best care."
    sites = {"uvl.example": {"/": page(f"<p>{text}</p>")}}
    data, _ = await ask(settings, sites, CLAIMS, domain="uvl.example", topics=["van_line_agent"])
    assert data["claims"] == []


@pytest.mark.parametrize(
    ("text", "statuses"),
    [
        ("CMMC is not a one-time event.", ["mentions"]),
        ("CMMC is expected to be required soon.", ["mentions"]),
        ("Contractors must meet CMMC Level 2.", ["mentions"]),
        ("Our policy templates are aligned with CMMC.", ["mentions"]),
        ("We ensure secure systems aligned with CMMC.", ["mentions"]),
        ("Non-FedRAMP cloud", ["mentions"]),
        ("Our leaders are SOC 2 certified.", ["mentions"]),
        ("Acme is a CMMC Registered Provider Organization.", ["mentions"]),
        ("Acme is an accredited CMMC-AB firm.", ["mentions"]),
        ("CMMC Compliant Organizations", ["mentions"]),
        ("Maintaining CMMC compliance can bring many benefits.", ["mentions"]),
        ("Protect your data and meet HIPAA requirements.", ["mentions"]),
        ("Acme does not perform the CMMC certification assessment.", ["mentions"]),
        ("We are CMMC compliant.", ["compliant"]),
        ("Our latest SOC 2 Type 2 report is ready.", ["audited"]),
        ("We are not CMMC certified.", ["not_certified"]),
    ],
)
async def test_talk_about_a_standard_is_no_certificate(
    settings: Settings, text: str, statuses: list[str]
) -> None:
    rows = await claims(settings, f"<p>{text}</p>", "security_compliance")
    assert [r["status"] for r in rows] == statuses


async def test_certified_inside_the_name_of_a_standard(settings: Settings) -> None:
    [row] = await claims(settings, "<p>ISO CERTIFIED 9001:2015</p>", "aerospace_quality")
    assert (row["standard"], row["status"]) == ("ISO 9001:2015", "certified")


async def test_a_certificate_on_a_page_about_a_client(settings: Settings) -> None:
    site = {
        "/": page("", nav=link("/case-studies/soc-2-compliance", "SOC 2 case study")),
        "/case-studies/soc-2-compliance": page("<p>The company is SOC 2 compliant.</p>"),
    }
    data, _ = await ask(settings, site, CLAIMS, topics=["security_compliance"])
    assert {r["status"] for r in data["claims"]} == {"mentions"}


async def test_two_different_numbers_are_pointed_out(settings: Settings) -> None:
    body = "<p>We manage 300 rental homes.</p><p>Our team manages 450 rental homes.</p>"
    data, _ = await ask(settings, page(body), CLAIMS, topics=["units_managed"])
    assert {r["low"] for r in data["claims"]} == {300, 450}
    assert any("300" in note and "450" in note for note in data["notes"])


async def test_the_name_of_the_company_is_no_count(settings: Settings) -> None:
    head = "<meta property='og:site_name' content='Seven Reefs Pools'>"
    line = "<p>Services offered by Seven Reefs Pools</p>"
    assert await claims(settings, line, "customers_served", head=head) == []


@pytest.mark.parametrize(
    ("topic", "sentence", "relation", "as_of"),
    [
        # A manager that leases homes lets them to tenants.
        ("units_managed", "We manage and lease 1,200 rental homes.", "managed", None),
        # Leasing trucks can be an offer to others.
        ("trucks", "Leasing 28 trucks since 1990.", None, None),
        # To operate is no relation, so the sentence does not say that all are owned.
        ("trucks", "We own or operate 28 trucks.", None, None),
        ("trucks", "We have 28 trucks managed by a partner.", None, None),
        # The day belongs to the prices and not to the count.
        ("units_managed", "We manage 350 homes and prices are as of March 2026.", "managed", None),
        ("units_managed", "We manage 350 homes as of March 2026.", "managed", "2026-03"),
    ],
)
async def test_a_number_gets_only_the_relation_and_day_of_its_own_words(
    settings: Settings, topic: str, sentence: str, relation: str | None, as_of: str | None
) -> None:
    [row] = await claims(settings, f"<p>{sentence}</p>", topic)
    assert (row["relation"], row["as_of"]) == (relation, as_of)


async def test_the_service_bays_of_one_shop_are_a_part(settings: Settings) -> None:
    [row] = await claims(settings, "<p>Our Dayton shop has 12 service bays.</p>", "service_bays")
    assert (row["status"], row["low"]) == ("part", 12)


async def test_owned_and_managed_homes_are_two_numbers(settings: Settings) -> None:
    body = "<p>We own 900 rental homes.</p><p>We manage 300 rental homes for other owners.</p>"
    data, _ = await ask(settings, page(body), CLAIMS, topics=["units_managed"])
    assert [row["low"] for row in data["claims"]] == [900, 300]
    assert data["disagreements"] == []


async def test_numbers_of_a_history_are_not_of_today(settings: Settings) -> None:
    site = {
        "/": page("", nav=link("/history", "Our history")),
        "/history": page(
            "<h3>368 stores</h3><p>The founder died and they closed 90 stores.</p>"
            "<p>Our chain grew to 165 stores.</p>"
        ),
    }
    data, _ = await ask(settings, site, CLAIMS, topics=["locations"])
    assert data["claims"] and all(r["status"] != "stated" for r in data["claims"])


async def test_x5_a_new_address_that_fails_now_leaves_a_hole(settings: Settings) -> None:
    """The company moved to another domain, and that one did not answer this time."""
    old = {"/": Reply(301, headers={"location": "https://acmeplumbing.com/"})}
    broken = Web(
        {"acmeplumbing.example": old, "acmeplumbing.com": {"/": httpx.ReadTimeout("late")}}
    )
    result = await call_adapter(
        adapter_for(broken, settings), CLAIMS, {"domain": "acmeplumbing.example"}
    )
    assert (result.data["status"], result.partial) == ("moved", True)
    # Another company at the new address is a finished answer.
    other = {"/": Reply(301, headers={"location": "https://globex.com/"})}
    result = await call_adapter(
        adapter_for(Web({"acmeplumbing.example": other}), settings),
        CLAIMS,
        {"domain": "acmeplumbing.example"},
    )
    assert (result.data["status"], result.partial) == ("moved", False)


async def test_a_minimum_of_homes_is_a_rule_and_not_a_count(settings: Settings) -> None:
    said = "<p>We manage {} 100 rental homes.</p>"
    (rule,) = await claims(settings, said.format("a minimum of"), "units_managed")
    (count,) = await claims(settings, said.format("at least"), "units_managed")
    assert (rule["status"], count["status"]) == ("mentions", "stated")


def test_the_input_says_where_a_company_without_a_website_is_found() -> None:
    said = str(company_sites.SiteInput.model_json_schema()["properties"]["domain"]["description"])
    assert "company without a website cannot be read" in said
    assert "listings.search" in said and "state-company-registers" in said
