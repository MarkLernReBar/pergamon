"""Product addresses and loading paths met on real websites, with made-up companies."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from conftest import call_adapter

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.providers import company_sites

SOFTWARE = "site.software"


@pytest.fixture(autouse=True)
def _no_pause(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)


def page(body: str) -> str:
    words = "<p>" + "We look after our customers in the whole county. " * 12 + "</p>"
    menu = "".join(f"<a href='/{n}'>{n}</a>" for n in ("news", "history", "team", "photos"))
    return f"<html><head><title>Acme</title></head><body>{menu}{words}{body}</body></html>"


def link(url: str, text: str = "Look") -> str:
    return f"<a href='{url}'>{text}</a>"


async def ask(
    settings: Settings, sites: dict[str, dict[str, Any]], domain: str = "acme.example", **more: Any
) -> tuple[dict[str, Any], list[str]]:
    asked: list[str] = []

    def web(request: httpx.Request) -> httpx.Response:
        asked.append(f"{request.url.host}{request.url.path}")
        found = sites.get(request.url.host)
        if found is None:
            raise httpx.ConnectError("no such host")
        answer = found.get(request.url.path)
        if isinstance(answer, Exception):
            raise answer
        if isinstance(answer, str):
            return httpx.Response(200, html=answer)
        return answer or httpx.Response(404, html="<h1>Not found</h1>")

    http = HttpGateway(settings, transport=httpx.MockTransport(web), resolve_dns=False)
    adapter = company_sites.build_adapters(settings, http)[0]
    result = await call_adapter(adapter, SOFTWARE, {"domain": domain, **more})
    return result.data, asked


_HOW: dict[str, Callable[[str], str]] = {
    "link": link,
    "script": "<script async src='{}'></script>".format,
    "frame": "<iframe src='{}'></iframe>".format,
    "form": "<form method='get' action='{}'><input name='q'></form>".format,
    "asset": "<link rel='stylesheet' href='{}'>".format,
}

# How it is linked, the address, the product and the account that the address names.
_ADDRESSES: list[tuple[str, str, str, str | None]] = [
    # Homes and associations
    (
        "script",
        "https://cdn.appfoliowebsites.com/sites/resources/js/appfolio-global-scripts.js",
        "AppFolio Property Manager",
        None,
    ),
    ("link", "https://passport.appf.io/sign_in?idp=x", "AppFolio Property Manager", None),
    (
        "link",
        "https://account.appfolio.com/realms/foliospace/protocol/openid-connect/auth",
        "AppFolio Property Manager",
        None,
    ),
    ("link", "https://birchpm.owa.rentmanager.com/#/login", "Rent Manager", "birchpm"),
    ("script", "https://cdn.rentmanager.com/js/GuestCardForm.js?ver=1", "Rent Manager", None),
    (
        "link",
        "https://app.propertyware.com/pw/portals/birch/tenant.action",
        "Propertyware",
        "birch",
    ),
    ("link", "https://app.propertyware.com/pw/index.html#/login", "Propertyware", None),
    ("link", "https://birch.rentvine.com/public/apply?unitID=1", "Rentvine", "birch"),
    ("link", "https://account.rentvine.com/auth/login", "Rentvine", None),
    (
        "link",
        "https://www.rentcafe.com/residentservices/apartmentsforrent/userlogin.aspx",
        "Yardi RentCafe",
        None,
    ),
    ("link", "https://birch.rentcafe.com/resident/birch/login", "Yardi RentCafe", "birch"),
    ("link", "https://secure.rentecdirect.com/tenants/login.php", "Rentec Direct", None),
    ("frame", "https://showmojo.com/aa11bb22cc/listings/mapsearch", "ShowMojo", None),
    ("script", "https://showmojo.com/iframe_v2.js", "ShowMojo", None),
    ("frame", "https://rentengine.io/c/birch?view=grid", "RentEngine", "birch"),
    ("link", "https://www.paylease.com/index_out.php?pm_id=0000", "Zego", None),
    ("link", "https://birch.managego.com/Tenant", "ManageGo", "birch"),
    ("link", "https://www.birch.managego.com", "ManageGo", "birch"),
    ("link", "https://portal.getaptly.com/form/aa/new/bb", "Aptly", None),
    ("script", "https://secure.rently.com/rently_integration.js", "Rently", None),
    ("script", "https://widget.showdigs.com/widget.js?id=0", "Showdigs", None),
    ("link", "https://portal.propertyboss.net/login/BIRCH_0", "PropertyBoss", "BIRCH_0"),
    ("link", "https://birch.condocerts.com/resale/", "CondoCerts", "birch"),
    ("link", "https://birch.vmsclientonline.com", "VMS", "birch"),
    # Holiday homes and hotels
    ("link", "https://ownerx.streamlinevrs.com/login", "Streamline", None),
    ("link", "https://birch.guestyowners.com/login", "Guesty", "birch"),
    ("script", "https://cdn.orez.io/hc/scripts/sitebundle.min.js?v=1", "OwnerRez", None),
    (
        "script",
        "https://static-production-nextjs.hostaway.com/_next/static/chunks/a.js",
        "Hostaway",
        None,
    ),
    ("link", "https://owner.escapia.com/dist/index.html", "Escapia", None),
    (
        "link",
        "https://checkout.lodgify.com/en/birch/1/reservation?currency=USD",
        "Lodgify",
        "birch",
    ),
    ("link", "https://us2.cloudbeds.com/en/reservation/aB1c2D", "Cloudbeds", "aB1c2D"),
    ("link", "https://us2.cloudbeds.com/reservation/aB1c2D", "Cloudbeds", "aB1c2D"),
    ("form", "https://be.synxis.com/?hotel=0", "SynXis", None),
    ("link", "https://direct-book.com/properties/birchdirect", "SiteMinder", "birchdirect"),
    ("link", "https://bookings.travelclick.com/0000?RatePlan=1", "iHotelier", "0000"),
    (
        "link",
        "https://secure.thinkreservations.com/birch/reservations",
        "ThinkReservations",
        "birch",
    ),
    ("link", "https://resnexus.com/resnexus/reservations/book/AAAA-0", "ResNexus", None),
    (
        "link",
        "https://live.ipms247.com/booking/book-rooms-birchinn",
        "eZee Reservation",
        "birchinn",
    ),
    ("link", "https://v2.reservationkey.com/0000/reserve", "ReservationKey", "0000"),
    ("link", "https://us01.iqwebbook.com/BIRCH0/", "roomMaster", "BIRCH0"),
    ("link", "https://via.eviivo.com/BirchInn0", "eviivo", "BirchInn0"),
    # Movers, trades and shops
    ("frame", "https://birch.chariotmove.com/customer/quote", "Chariot", "birch"),
    ("link", "https://fox.hellomoving.com/birchmove/index.htm", "Granot", "birchmove"),
    ("link", "https://app.supermove.co/0/birch/request", "Supermove", "birch"),
    ("link", "https://birch.myservicetitan.com/login", "ServiceTitan", "birch"),
    ("frame", "https://go.servicetitan.com/webscheduler?tenantid=0", "ServiceTitan", None),
    ("link", "https://book.housecallpro.com/book/Birch/0000", "Housecall Pro", None),
    ("link", "https://clienthub.getjobber.com/booking/0000-aaaa", "Jobber", "0000-aaaa"),
    ("script", "https://plugin.contractorcommerce.com?key=0", "Contractor Commerce", None),
    ("link", "https://app.shopmonkey.cloud/public/quote-request/0000", "Shopmonkey", None),
    ("script", "https://booking.tekmetric.com/iframe/modal.js", "Tekmetric", None),
    # Gyms, clubs and flight schools
    ("link", "https://clients.mindbodyonline.com/classic/ws?studioid=0000", "Mindbody", "0000"),
    ("frame", "https://birch.pushpress.com/open/calendar?framed=1", "PushPress", "birch"),
    ("link", "https://birch.wodify.com/OnlineSalesPage/Main?q=1", "Wodify", "birch"),
    ("link", "https://birch.sites.zenplanner.com/login.cfm", "Zen Planner", "birch"),
    ("link", "https://birch.gymmasteronline.com/portal", "GymMaster", "birch"),
    ("frame", "https://widgets.courtreserve.com/Online/Public/EmbedCode/0/0", "CourtReserve", None),
    ("link", "https://www.10sportal.com/club/login/birch-tennis/", "RacquetDesk", "birch-tennis"),
    ("link", "https://secure.rec1.com/OH/birch-oh/catalog", "CivicRec", "birch-oh"),
    ("link", "https://birchweb.myvscloud.com/webtrac/web/", "WebTrac", None),
    ("link", "https://www.flightcircle.com/v1/", "Flight Circle", None),
    ("link", "https://www.flightcircle.com", "Flight Circle", None),
    ("link", "http://my.schedulemaster.com", "ScheduleMaster", None),
    ("link", "https://prod.myfbo.com/link.asp?fbo=birc", "MyFBO", "birc"),
    ("link", "https://birch.flychronos.com/clients/sign_in", "Chronos", "birch"),
    # Flooring stores
    ("script", "https://cdn.roomvo.com/static/scripts/b2b/birch.js", "Roomvo", None),
    (
        "script",
        "https://www.floorlytics.broadlu.me/ff8/scitylana.min.js",
        "Broadlume website",
        None,
    ),
    ("link", "https://webpayments.cyncly.com/webPay/0000-aaaa", "Cyncly Payments", None),
    ("form", "https://qconnect.qfloors.com/payments/?companyId=birch0", "QFloors", "birch0"),
    ("link", "https://birch.cincconnect.com/", "CINC WebAxis", "birch"),
    # Dumpster rental, holiday homes and patient portals
    ("asset", "https://dockethosting2.com/birch/wp-content/style.css", "Docket", "birch"),
    ("asset", "https://api.wander.com/site/style.css", "Wander", None),
    ("link", "https://www.medentmobile.com/portal/index.php", "MEDENT", None),
    ("link", "https://birchapp.eclinicalweb.com/portal/1/jsp/login.jsp", "eClinicalWorks", None),
    # Payment pages, boats and restaurants
    ("link", "https://secure.soft-pak.com/birch", "Soft-Pak", "birch"),
    ("link", "https://birch.connectboosterportal.com/paynow", "ConnectBooster", "birch"),
    ("link", "https://birch.connectboosteronline.com/", "ConnectBooster", "birch"),
    (
        "link",
        "https://www.hoabankservices.com/OnlinePayments/payment.aspx",
        "HOABankServices",
        None,
    ),
    ("form", "https://abc.eunify.com/Login", "eUnify", None),
    (
        "link",
        "https://pay.allianceassociationbank.com/Home",
        "Alliance Association Bank payments",
        None,
    ),
    ("link", "https://smartpay.profitstars.com/express/BIRCH", "SmartPay Express", "BIRCH"),
    ("link", "https://reservations.waverez.com/birch", "WaveRez", "birch"),
    ("link", "https://www.opentable.com/restref/client/?restref=1&lang=en-US", "OpenTable", "1"),
    ("link", "https://www.opentable.com/r/birch-house-alton", "OpenTable", "birch-house-alton"),
    ("link", "https://www.opentable.com/birch-house-alton?ref=9", "OpenTable", "birch-house-alton"),
    ("script", "https://www.opentable.com/widget/reservation/loader?rid=1", "OpenTable", None),
    ("link", "https://www.clover.com/online-ordering/birch-house", "Clover", "birch-house"),
]


@pytest.mark.parametrize(("where", "url", "product", "account"), _ADDRESSES)
async def test_addresses_met_on_real_sites(
    settings: Settings, where: str, url: str, product: str, account: str | None
) -> None:
    data, _ = await ask(settings, {"acme.example": {"/": page(_HOW[where](url))}})
    [row] = data["products"]
    assert (row["product"], row["account"], row["found_as"]) == (product, account, where)


@pytest.mark.parametrize(
    "url",
    [
        "https://www.pushpress.com",
        "https://www.wodify.com/products/core",
        "https://zenplanner.com/",
        "https://www.glofox.com",
        "https://www.tekmetric.com/",
        "https://resnexus.com",
        "https://www.broadlume.com/products/websites",
        "https://get.roomvo.com/product",
        "https://www.vagaro.com/pro/fitness-software",
        "https://www.chariotmove.com/",
        "https://www.homewisedocs.com/about",
        "https://secure.rently.com.evil.example/rently_integration.js",
        "https://www.yourdocket.com/features",
        "https://mybinboss.com/features/online-booking/",
        "https://app.mybinboss.com/sign-up",
        "https://www.wander.com/property/lake-house",
        "https://www.medentmobile.com/",
        "https://soft-pak.com/web-pak/",
        "https://portal.soft-pak.com/",
        "https://www.connectbooster.com/",
        "https://www.waverez.com/solutions/boat-rental-software/",
        "https://www.opentable.com/legal/privacy-policy",
        "https://www.opentable.com/",
        "https://www.clover.com/pos-solutions/clover-ordering-websites",
    ],
)
async def test_the_makers_own_pages_are_no_sign(settings: Settings, url: str) -> None:
    data, _ = await ask(settings, {"acme.example": {"/": page(link(url, "Website by"))}})
    assert data["products"] == []


@pytest.mark.parametrize(
    ("url", "product"),
    [("https://www.yourdocket.com", "Docket"), ("https://www.wander.com/os", "Wander")],
)
async def test_powered_by_is_a_weaker_sign(settings: Settings, url: str, product: str) -> None:
    data, _ = await ask(settings, {"acme.example": {"/": page(link(url, f"Powered by {product}"))}})
    [row] = data["products"]
    assert (row["product"], row["confidence"]) == (product, "medium")


async def test_a_script_added_by_a_line_of_code(settings: Settings) -> None:
    code = (
        "<script>window.onload = function() { const s = document.createElement('script'); "
        "s.src = 'https:\\/\\/booking.tekmetric.com/iframe/modal.js?time=' + 1; }</script>"
        "<script>(function(){ var t=document.createElement('script');"
        't.src="//chat.housecallpro.com/proChat.js"; })()</script>'
        "<script>var note = 'https://embed.elromco.com/integration.js'; x.src = 'none';</script>"
    )
    data, _ = await ask(settings, {"acme.example": {"/": page(code)}})
    assert {p["product"]: p["found_as"] for p in data["products"]} == {
        "Tekmetric": "script",
        "Housecall Pro": "script",
    }


@pytest.mark.parametrize(
    "fault",
    [
        httpx.ConnectError("[SSL] certificate has expired"),
        httpx.ReadTimeout("slow"),
        httpx.ProxyError("502 Bad Gateway"),
        httpx.Response(404, html="<h1>Not found</h1>"),
    ],
)
async def test_the_other_name_of_a_site_is_tried(settings: Settings, fault: Any) -> None:
    home = page(link("https://acme.managebuilding.com/", "Tenants"))
    sites = {"acme.example": {"/": fault}, "www.acme.example": {"/": home}}
    data, asked = await ask(settings, sites)
    assert data["status"] == "found" and asked == ["acme.example/", "www.acme.example/"]


async def test_a_new_domain_with_the_same_name_is_read(settings: Settings) -> None:
    moved = httpx.Response(301, headers={"location": "http://www.birchmovers.example/"})
    home = page(link("https://birch.moveitpro.com/iframe/quote", "Quote"))
    sites = {"birchmovers.test": {"/": moved}, "www.birchmovers.example": {"/": home}}
    data, _ = await ask(settings, sites, "birchmovers.test")
    assert data["status"] == "found"
    assert data["moved_to"] == "https://www.birchmovers.example/"
    assert any("birchmovers.example" in note for note in data["notes"])


async def test_a_domain_of_another_company_is_not_read(settings: Settings) -> None:
    moved = httpx.Response(301, headers={"location": "https://quarrygroup.example/"})
    sites = {"birchmovers.test": {"/": moved}, "quarrygroup.example": {"/": page("")}}
    data, asked = await ask(settings, sites, "birchmovers.test")
    assert data["status"] == "moved" and data["products"] is None
    assert asked == ["birchmovers.test/"]


@pytest.mark.parametrize(
    ("one", "other", "same"),
    [
        ("birchmoving.test", "birch-moving.example", True),
        ("birchmovers.test", "birchmovingandstorage.example", True),
        ("birch-plumbing.test", "gobirchplumbing.example", True),
        # Two companies of one trade share only the word for it.
        ("birchplumbing.test", "quarryplumbing.example", False),
        ("birchheatingandair.test", "quarryheatingandair.example", False),
        ("oakpropertymanagement.test", "elmpropertymanagement.example", False),
    ],
)
def test_a_shared_trade_is_no_shared_name(one: str, other: str, same: bool) -> None:
    assert company_sites._same_name(one, other) is same


async def test_the_login_one_step_below_a_page_for_residents(settings: Settings) -> None:
    site = {
        "/": page(link("/residents", "Residents")),
        "/residents": page(link("/residents/pay-rent", "Pay rent")),
        "/residents/pay-rent": page(link("https://acme.managebuilding.com/", "Go")),
    }
    data, asked = await ask(settings, {"acme.example": site})
    assert asked[-1] == "acme.example/residents/pay-rent"
    assert data["products"][0]["product"] == "Buildium"


async def test_a_login_on_a_name_below_the_site(settings: Settings) -> None:
    sites = {
        "acme.example": {"/": page(link("https://portal.acme.example/", "Client login"))},
        "portal.acme.example": {"/": page(link("https://acme.managebuilding.com/", "Go"))},
    }
    data, asked = await ask(settings, sites)
    assert asked == ["acme.example/", "portal.acme.example/"]
    assert data["products"][0]["product"] == "Buildium"


@pytest.mark.parametrize(
    ("product", "looked"),
    [("Flight Circle", 1), ("Roomvo", 1), ("RacquetDesk", 1), ("10sPortal", 1)],
)
async def test_new_products_can_be_asked_for(settings: Settings, product: str, looked: int) -> None:
    data, _ = await ask(settings, {"acme.example": {"/": page("")}}, product=product)
    assert data["status"] == "no_sign_found" and data["products_looked_for"] == looked


@pytest.mark.parametrize("product", ["RFMS", "RollMaster", "Talon ETA", "Flight"])
async def test_products_without_a_proven_address(settings: Settings, product: str) -> None:
    data, asked = await ask(settings, {"acme.example": {"/": page("")}}, product=product)
    assert data["status"] == "not_covered" and asked == []


def test_every_address_names_one_product_only() -> None:
    seen: dict[str, str] = {}
    for product in company_sites._PRODUCTS:
        for rule in product["rules"]:
            for path in rule.get("paths", ["*"]):
                key = f"{rule['host']} {path} {rule.get('only')}"
                assert seen.setdefault(key, product["product"]) == product["product"], key


@pytest.mark.parametrize(
    ("body", "product"),
    [
        ("<iframe src='https://app.mybinboss.com/storefront/?company=acme'></iframe>", "Bin Boss"),
        (link("https://forms.yourdocket.com/acme", "Questions?"), "Docket"),
        (link("https://client.yourdocket.com/review/abc123", "5 stars"), "Docket"),
    ],
)
async def test_booking_software_of_a_dumpster_firm(
    settings: Settings, body: str, product: str
) -> None:
    data, _ = await ask(settings, {"acme.example": {"/": page(body)}})
    assert [row["product"] for row in data["products"]] == [product]
