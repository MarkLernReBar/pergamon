"""What a register reply says is kept, and a reply that says nothing is no empty answer.

The real adapters answer through the real gateway. All names and numbers are invented.
"""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.errors import UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import hotel_search, uk_tenders
from pergamon.providers.factory import build_adapters
from pergamon.providers.utils import site_fields, web_address
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research


class Desk:
    """Every provider behind the gateway. ``reply`` is what each publisher answers."""

    def __init__(self, settings: Settings) -> None:
        self.reply: Any = {}
        self.settings = settings
        self.http = HttpGateway(
            settings, transport=httpx.MockTransport(self.serve), resolve_dns=False
        )
        self.registry = ProviderRegistry(build_adapters(settings, self.http))
        self.gateway = Gateway(
            settings=settings, registry=self.registry, http=self.http, cache=MemoryCache()
        )

    def serve(self, request: httpx.Request) -> httpx.Response:
        found = self.reply(request) if callable(self.reply) else self.reply
        if isinstance(found, httpx.Response):
            return found
        return httpx.Response(200, json=found)

    async def ask(self, provider: str, capability: str, **options: Any) -> ExecuteResponse:
        request = ExecuteRequest(provider=provider, capability=capability, options=options)
        return await self.gateway.execute(request, request_id="test")

    async def status(self, provider: str, capability: str, **options: Any) -> str:
        call = RecordCall(provider=provider, capability=capability, options=options)
        research = Research(self.registry, self.gateway, 10)
        read = await research.read(RecordsRequest(calls=[call], limit=20), "test")
        return read.status


@pytest.fixture
async def desk(settings: Settings):
    made = Desk(
        settings.model_copy(update={"feed_sites": {"news": "https://news.example.com/a/feed.xml"}})
    )
    yield made
    await made.http.close()


FRENCH = {
    "siren": "100000009",
    "nom_complet": "EXEMPLE ATELIER",
    "etat_administratif": "A",
    "date_creation": "1970-01-01",
    "nombre_etablissements": 3,
    "nombre_etablissements_ouverts": 0,
    "siege": {
        "adresse": "1 RUE EXEMPLE 75001 PARIS",
        "siret": "10000000900011",
        "etat_administratif": "F",
        "date_fermeture": "2001-02-03",
    },
}
NORWEGIAN = {
    "organisasjonsnummer": "900000001",
    "navn": "EKSEMPEL AS",
    "konkurs": False,
    "underAvvikling": True,
    "underAvviklingDato": "2026-03-04",
    "underTvangsavviklingEllerTvangsopplosning": False,
}
FINNISH = {
    "businessId": {"value": "0000001-9"},
    "names": [{"name": "Esimerkki Oy"}],
    "tradeRegisterStatus": "1",
}
ROR = {
    "id": "https://ror.org/0abcdefg1",
    "names": [{"types": ["ror_display"], "value": "Example Institute"}],
    "status": "active",
}
DAY = {"start_date": "2026-01-05", "end_date": "2026-01-06"}

NOTICE = {"message": "Service under maintenance", "status": "unavailable"}
REGISTER_CALLS = [
    ("brreg-enhetsregisteret", "companies.search", {"name": "Eksempel"}),
    ("brreg-enhetsregisteret", "companies.get", {"organisation_number": "900000001"}),
    ("fr-recherche-entreprises", "companies.search", {"query": "exemple"}),
    ("fr-recherche-entreprises", "companies.get", {"siren": "100000009"}),
    ("ror", "organizations.search", {"query": "example"}),
    ("ror", "organizations.get", {"ror_id": "0abcdefg1"}),
    ("finland-prh", "companies.search", {"name": "Esimerkki"}),
    ("brasilapi", "companies.get", {"cnpj": "00000000000191"}),
    ("uk-findthatcharity", "organizations.get", {"orgid": "GB-CHC-100000"}),
    ("treasury-fiscaldata", "debt_to_penny.series", DAY),
    ("treasury-fiscaldata", "avg_interest_rates.series", DAY),
    ("treasury-fiscaldata", "rates_of_exchange.series", DAY),
    ("frankfurter", "rates.range", DAY),
    ("frankfurter", "rates.latest", {}),
    ("frankfurter", "currencies.list", {}),
    ("wordpress-plugins", "plugins.get", {"plugin": "example-forms"}),
    ("clinicaltrials", "studies.get", {"nct_id": "NCT00000001"}),
    ("federalregister", "documents.get", {"document_number": "2026-00001"}),
    ("usaspending", "awards.get", {"award_id": "CONT_AWD_EXAMPLE"}),
]


@pytest.mark.parametrize("reply", [{}, NOTICE, {"error": "unavailable"}])
@pytest.mark.parametrize(("provider", "capability", "options"), REGISTER_CALLS)
async def test_x5_a_notice_with_status_200_is_an_error_and_is_not_kept(
    desk: Desk, provider: str, capability: str, options: dict[str, Any], reply: dict[str, Any]
) -> None:
    desk.reply = reply
    for _ in range(2):
        with pytest.raises(UpstreamError):
            await desk.ask(provider, capability, **options)
    assert await desk.status(provider, capability, **options) != "empty"


async def test_plugin_record_without_its_installs_is_not_zero_installs(desk: Desk) -> None:
    desk.reply = {"slug": "example-forms", "name": "Example Forms"}
    with pytest.raises(UpstreamError, match="active_installs"):
        await desk.ask("wordpress-plugins", "plugins.get", plugin="example-forms")


PLUGIN = {"slug": "example-forms", "name": "Example Forms", "active_installs": 80_000}


async def test_x5_a_notice_for_a_plugin_is_forgotten_when_the_publisher_recovers(
    desk: Desk,
) -> None:
    for notice in ({"error": "unavailable"}, {}, PLUGIN | {"active_installs": None}):
        desk.reply = notice
        with pytest.raises(UpstreamError):
            await desk.ask("wordpress-plugins", "plugins.get", plugin="example-forms")
    desk.reply = lambda request: httpx.Response(
        200, json=PLUGIN if "plugin_information" in str(request.url) else {}
    )
    found = await desk.ask("wordpress-plugins", "plugins.get", plugin="example-forms")
    assert (found.data["active_installs"], found.data["installs_band"]) == (80_000, "80,000+")
    # What the record does not give is unknown and not zero.
    for name in ("ratings_count", "downloads_all_time", "support_threads", "open_support_threads"):
        assert found.data[name] is None


async def test_x1_the_plugin_of_a_platform_company_keeps_its_domain(desk: Desk) -> None:
    def row(slug: str, maker: str) -> dict[str, Any]:
        page = "https://www.trustpilot.com/reviews/example"
        user = f"https://profiles.wordpress.org/{slug}/"
        return PLUGIN | {"slug": slug, "author": maker, "author_profile": user, "homepage": page}

    rows = [row("own-widget", "Trustpilot A/S"), row("other-widget", "Example Maker")]
    desk.reply = {"info": {"results": 2}, "plugins": rows}
    found = await desk.ask("wordpress-plugins", "plugins.search", query="forms")
    assert [one["website_domain"] for one in found.data["plugins"]] == ["trustpilot.com", None]


async def test_a_plugin_row_without_installs_is_unknown_and_not_zero(desk: Desk) -> None:
    bare = {"slug": "bare-forms", "name": "Bare Forms", "author_profile": "https://x.test/a/"}
    known = bare | {"slug": "known-forms", "active_installs": 0}
    desk.reply = {"info": {"results": 2}, "plugins": [bare, known]}
    found = await desk.ask("wordpress-plugins", "plugins.search", query="forms")
    assert [(row["active_installs"], row["installs_band"]) for row in found.data["plugins"]] == [
        (None, None),
        (0, "fewer than 10"),
    ]
    for limits in ({"max_installs": 10}, {"min_installs": 0}):
        found = await desk.ask("wordpress-plugins", "plugins.search", query="forms", **limits)
        assert [row["slug"] for row in found.data["plugins"]] == ["known-forms"]
    found = await desk.ask("wordpress-plugins", "makers.search", query="forms")
    assert found.data["makers"][0]["total_installs"] is None


NONE = [
    ("brreg-enhetsregisteret", {"name": "x"}, {"page": {"totalElements": 0, "totalPages": 0}}),
    ("fr-recherche-entreprises", {"query": "x"}, {"results": [], "total_results": 0}),
    ("finland-prh", {"name": "x"}, {"companies": [], "totalResults": 0}),
]


@pytest.mark.parametrize(("provider", "options", "reply"), NONE)
async def test_x5_a_true_zero_stays_an_empty_answer(
    desk: Desk, provider: str, options: dict[str, Any], reply: dict[str, Any]
) -> None:
    desk.reply = reply
    found = await desk.ask(provider, "companies.search", **options)
    assert (found.data["records"], found.data["count"]) == ([], 0)
    assert await desk.status(provider, "companies.search", **options) == "empty"


AGAINST = [
    ("brreg-enhetsregisteret", {"name": "x"}, {"page": {"totalElements": 4}}),
    ("fr-recherche-entreprises", {"query": "x"}, {"results": [], "total_results": 4}),
    # Without the list, only the publisher that leaves it out may give a zero.
    ("fr-recherche-entreprises", {"query": "x"}, {"total_results": 0}),
    ("finland-prh", {"name": "x"}, {"companies": [], "totalResults": 4}),
    ("finland-prh", {"name": "x"}, {"companies": [{"names": []}], "totalResults": 1}),
]


@pytest.mark.parametrize(("provider", "options", "reply"), AGAINST)
async def test_x5_an_empty_list_against_the_total_is_an_error(
    desk: Desk, provider: str, options: dict[str, Any], reply: dict[str, Any]
) -> None:
    desk.reply = reply
    with pytest.raises(UpstreamError):
        await desk.ask(provider, "companies.search", **options)


async def test_x5_a_page_past_the_end_is_empty(desk: Desk) -> None:
    desk.reply = {"page": {"totalElements": 4, "totalPages": 1, "number": 3}}
    found = await desk.ask("brreg-enhetsregisteret", "companies.search", name="x", page=3)
    assert (found.data["count"], found.data["total"]) == (0, 4)


@pytest.mark.parametrize(
    ("provider", "capability", "options", "reply"),
    [
        (
            "brreg-enhetsregisteret",
            "companies.search",
            {"name": "x"},
            {"_embedded": {"enheter": [NORWEGIAN, {"navn": "X"}]}, "page": {"totalElements": 2}},
        ),
        (
            "fr-recherche-entreprises",
            "companies.search",
            {"query": "x"},
            {"results": [FRENCH, {}], "total_results": 2},
        ),
        ("ror", "organizations.search", {"query": "x"}, {"items": [ROR, {}]}),
        ("finland-prh", "companies.search", {"name": "x"}, {"companies": [FINNISH, {}]}),
        (
            "treasury-fiscaldata",
            "debt_to_penny.series",
            DAY,
            {"data": [{"record_date": "2026-01-05"}, {}], "meta": {"total-count": 2}},
        ),
    ],
)
async def test_a_row_without_its_id_is_left_out_and_counted(
    desk: Desk, provider: str, capability: str, options: dict[str, Any], reply: dict[str, Any]
) -> None:
    desk.reply = reply
    found = await desk.ask(provider, capability, **options)
    assert found.data["count"] == len(found.primitives) == 1
    assert "1 of 2 rows" in found.data["note"]


async def test_french_company_without_an_open_site_says_so(desk: Desk) -> None:
    desk.reply = {"results": [FRENCH], "total_results": 1}
    found = await desk.ask("fr-recherche-entreprises", "companies.get", siren="100000009")
    record = found.data["record"]
    assert (record["status"], record["address"]) == ("active", "1 RUE EXEMPLE 75001 PARIS")
    facts = {
        "establishments": 3,
        "establishments_open": 0,
        "head_office_status": "closed",
        "head_office_closed_on": "2001-02-03",
    }
    assert facts.items() <= record.items()
    assert facts.items() <= found.primitives[0].attributes.items()
    assert "not of a site" in record["status_note"]
    assert "None of its sites is open" in record["status_note"]
    assert "head office in address is closed" in record["status_note"]


async def test_french_company_with_open_sites_and_one_without_the_facts(desk: Desk) -> None:
    office = {**FRENCH["siege"], "etat_administratif": "A", "date_fermeture": None}
    desk.reply = {"results": [FRENCH | {"nombre_etablissements_ouverts": 2, "siege": office}]}
    found = await desk.ask("fr-recherche-entreprises", "companies.get", siren="100000009")
    record = found.data["record"]
    assert (record["head_office_status"], record["establishments_open"]) == ("open", 2)
    assert record["head_office_closed_on"] is None
    assert "None of" not in record["status_note"] and "closed" not in record["status_note"]
    desk.reply = {"results": [{"siren": "100000017", "etat_administratif": "C"}]}
    found = await desk.ask("fr-recherche-entreprises", "companies.get", siren="100000017")
    record = found.data["record"]
    assert record["status"] == "ceased"
    # What the register does not say stays unknown.
    assert record["establishments_open"] is record["head_office_status"] is None
    assert record["status_note"] is None


async def test_norwegian_company_that_is_wound_up_says_so_and_since_when(desk: Desk) -> None:
    desk.reply = NORWEGIAN
    found = await desk.ask(
        "brreg-enhetsregisteret", "companies.get", organisation_number="900000001"
    )
    record = found.data["record"]
    assert (record["status"], record["winding_up"]) == ("registered", True)
    assert record["winding_up_since"] == "2026-03-04"
    assert (record["forced_dissolution"], record["deleted_on"]) == (False, None)
    assert record["status_note"] == "The register also says that it is being wound up."
    assert found.primitives[0].attributes["winding_up_since"] == "2026-03-04"


async def test_norwegian_forced_dissolution_deletion_and_a_plain_company(desk: Desk) -> None:
    desk.reply = NORWEGIAN | {
        "underAvvikling": False,
        "underTvangsavviklingEllerTvangsopplosning": True,
        "tvangsopplostPgaManglendeRevisorDato": "2026-05-06",
        "slettedato": "2026-07-08",
    }
    asked = {"organisation_number": "900000001"}
    record = (await desk.ask("brreg-enhetsregisteret", "companies.get", **asked)).data["record"]
    assert (record["status"], record["winding_up"]) == ("registered", False)
    assert record["forced_dissolution"] is True
    assert record["forced_dissolution_since"] == "2026-05-06"
    assert record["deleted_on"] == "2026-07-08"
    assert "in forced dissolution and was deleted on 2026-07-08" in record["status_note"]
    desk.reply = {"organisasjonsnummer": "900000028", "navn": "VANLIG AS", "konkurs": False}
    asked = {"organisation_number": "900000028"}
    record = (await desk.ask("brreg-enhetsregisteret", "companies.get", **asked)).data["record"]
    assert (record["winding_up"], record["status_note"]) == (None, None)


async def test_finnish_open_proceedings_stand_beside_the_status(desk: Desk) -> None:
    situations = [
        {"type": "SELTILA", "registrationDate": "2026-02-03"},
        {"type": "SANE", "registrationDate": "2019-01-01", "endDate": "2021-01-01"},
    ]
    desk.reply = {"companies": [FINNISH | {"companySituations": situations}], "totalResults": 1}
    found = await desk.ask("finland-prh", "companies.search", name="Esimerkki")
    [record] = found.data["records"]
    assert record["proceedings"] == [{"code": "SELTILA", "since": "2026-02-03"}]
    assert found.primitives[0].attributes["proceedings"] == record["proceedings"]


RECALL = {
    "RecallID": 1,
    "RecallNumber": "00001",
    "RecallDate": "2026-01-02T00:00:00",
    "LastPublishDate": "2026-02-03T00:00:00",
    "Title": "Example kettles recalled",
    "Products": [{"Name": "Kettle", "NumberOfUnits": "About 12,300"}],
    "Importers": [{"Name": "Example Imports Inc."}],
    "Manufacturers": [{"Name": "Example Works Ltd."}, {"Name": "Example Imports Inc."}],
    "Distributors": [],
    "Retailers": [{"Name": "Example stores nationwide from May to June for about $30"}],
}


async def _recall(desk: Desk, **changes: Any) -> dict[str, Any]:
    desk.reply = [RECALL | changes]
    day = {"start_date": "2026-01-02", "end_date": "2026-01-02"}
    desk.gateway._cache = MemoryCache()
    found = await desk.ask("cpsc", "recalls.search", **day)
    assert found.primitives[0].attributes == found.data["records"][0]
    return found.data["records"][0] | {"organizer": found.primitives[0].organizer}


async def test_recall_keeps_the_units_and_each_firm_with_its_role(desk: Desk) -> None:
    record = await _recall(desk)
    assert (record["units_as_printed"], record["units"]) == ("About 12,300", 12_300)
    assert record["units_by_product"] == []
    assert record["firms"] == [
        {"name": "Example Imports Inc.", "role": "importer"},
        {"name": "Example Works Ltd.", "role": "manufacturer"},
        {"name": "Example Imports Inc.", "role": "manufacturer"},
        {
            "name": "Example stores nationwide from May to June for about $30",
            "role": "retailer",
        },
    ]
    assert record["companies"] == ["Example Imports Inc.", "Example Works Ltd."]
    assert record["last_published"] == "2026-02-03T00:00:00"
    # The record does not say which of them runs the recall.
    assert record["organizer"] is None


@pytest.mark.parametrize(
    ("printed", "units"),
    [
        ("About 1.5 million", 1_500_000),
        ("2 million units", 2_000_000),
        ("450", 450),
        ("About 12,300 (In addition, about 500 were sold in Canada)", None),
        ("About 1,200 units and 300 cases", None),
        ("More than 5,000", None),
        ("Unknown", None),
    ],
)
async def test_units_are_a_number_only_when_the_text_is_clear(
    desk: Desk, printed: str, units: int | None
) -> None:
    record = await _recall(desk, Products=[{"Name": "Kettle", "NumberOfUnits": printed}])
    assert (record["units_as_printed"], record["units"]) == (printed, units)


async def test_units_of_one_product_stay_with_that_product(desk: Desk) -> None:
    products = [{"Name": "Kettle", "NumberOfUnits": "About 1,000"}, {"Name": "Toaster"}]
    record = await _recall(desk, Products=products)
    assert (record["units_as_printed"], record["units"]) == (None, None)
    assert record["units_by_product"] == [
        {"product": "Kettle", "units_as_printed": "About 1,000", "units": 1_000},
        {"product": "Toaster", "units_as_printed": None, "units": None},
    ]
    record = await _recall(desk, Products=[{"Name": "Kettle"}, {"Name": "Toaster"}])
    assert record["units_by_product"] == []


async def test_units_of_several_products_are_not_added_or_mixed(desk: Desk) -> None:
    products = [
        {"Name": "Kettle", "NumberOfUnits": "About 1,000"},
        {"Name": "Toaster", "NumberOfUnits": "About 2,000"},
    ]
    record = await _recall(desk, Products=products)
    assert (record["units_as_printed"], record["units"]) == (None, None)
    assert record["units_by_product"] == [
        {"product": "Kettle", "units_as_printed": "About 1,000", "units": 1_000},
        {"product": "Toaster", "units_as_printed": "About 2,000", "units": 2_000},
    ]


@pytest.mark.parametrize(
    ("printed", "website", "web_page", "keeps_text"),
    [
        ("www.example.com", "https://www.example.com", None, False),
        ("HTTPS://WWW.EXAMPLE.COM", "https://www.example.com", None, False),
        ("https:/example.com", "https://example.com", None, False),
        ("https://http://example.com/a", "http://example.com/a", None, False),
        ("http://example.com/a?b=1,2;3", "http://example.com/a?b=1,2;3", None, False),
        ("www.example.com; www.example.org", "https://www.example.com", None, True),
        ("www.example.com;www.example.org", "https://www.example.com", None, True),
        ("example.com and example.org", "https://example.com", None, True),
        ("www.example.com/our bank", "https://www.example.com", None, True),
        ("www.example.com (closed)", "https://www.example.com", None, True),
        ("info@example.com", None, None, True),
        ("Ask at the desk", None, None, True),
        ("none", None, None, False),
        ("N/A", None, None, False),
        ("-", None, None, False),
        ("http://", None, None, False),
        ("/about/example-1", None, None, False),
        ("#", None, None, False),
        ("//www.example.com", "https://www.example.com", None, False),
        ("#1 plumber www.example.com", "https://www.example.com", None, True),
        ("Our site: example.com", "https://example.com", None, True),
        ("www.example.com our bank", "https://www.example.com", None, True),
        # A space inside an address. A part of it is another address, which is wrong.
        ("www.example.co m", None, None, True),
        ("www.example.co .uk", None, None, True),
        ("www.first bank.com", None, None, True),
        ("first bank.com", None, None, True),
        ("www.example.com/home page.html", "https://www.example.com", None, True),
        ("index.html", None, None, True),
        ("http://www.example.com/a_(b)", "http://www.example.com/a_(b)", None, False),
        ("(www.example.com).", "https://www.example.com", None, False),
        ("www.example.no og www.example.com", "https://www.example.no", None, True),
        ("192.0.2.1", None, None, True),
        ("www.facebook.com/example", None, "https://www.facebook.com/example", False),
        ("www.facebook.com/example www.example.com", "https://www.example.com", None, True),
        ("www.facebook.com", None, "https://www.facebook.com", False),
        (
            "www.facebook.com www.facebook.com/example",
            None,
            "https://www.facebook.com/example",
            True,
        ),
        ("example.wordpress.com", "https://example.wordpress.com", None, False),
        ("", None, None, False),
    ],
)
def test_website_text_is_one_address_or_kept_as_printed(
    printed: str, website: str | None, web_page: str | None, keeps_text: bool
) -> None:
    text = printed if keeps_text else None
    assert site_fields(printed) == {
        "website": website, "web_page": web_page, "website_text": text,
    }  # fmt: skip


@pytest.mark.parametrize(
    ("printed", "names", "own"),
    [
        ("https://www.google.com/", ("Google LLC",), True),
        ("booking.com", ("Booking.com B.V.",), True),
        ("www.theknot.com", ("The Knot Worldwide",), True),
        ("www.bbb.org", ("Better Business Bureau of Example County",), True),
        ("www.dnb.com", ("Dun & Bradstreet, Inc.",), True),
        ("www.facebook.com", ("Example Holdings", None, "Facebook"), True),
        ("www.google.com/maps/example", ("Google LLC",), False),
        ("www.google.com", ("Example Google Shop",), False),
        ("www.google.com", ("",), False),
        ("x.com", ("Xample Corp",), False),
    ],
)
def test_a_platform_company_keeps_its_own_front_page_as_website(
    printed: str, names: tuple[str | None, ...], own: bool
) -> None:
    site = site_fields(printed, *names)
    address = web_address(printed)
    assert (site["website"], site["web_page"]) == ((address, None) if own else (None, address))
    assert site["website_text"] is None


def test_a_page_of_the_directory_itself_is_no_website() -> None:
    site = site_fields("https://list.example.org/firm/1", own_hosts=("list.example.org",))
    assert (site["website"], site["web_page"]) == (None, "https://list.example.org/firm/1")


def test_https_is_put_only_before_one_plain_address() -> None:
    assert web_address("www.example.edu/aid") == "https://www.example.edu/aid"
    for text in ("none", "www.example.edu/aid office", "www.example.edu; www.example.org"):
        assert web_address(text) == text
    assert site_fields("www.example.com", add_scheme=False)["website"] == "www.example.com"


def _bank(printed: str) -> dict[str, Any]:
    row = {"CERT": 1, "NAME": "Example Bank", "STALP": "TX", "ACTIVE": 1, "WEBADDR": printed}
    return {"meta": {"total": 1}, "data": [{"data": row}]}


async def test_x1_a_page_on_another_site_is_no_website_of_a_bank(desk: Desk) -> None:
    desk.reply = _bank("www.facebook.com/examplebank")
    found = await desk.ask("fdic-banks", "institutions.get", cert=1)
    bank = found.data["institution"]
    page = "https://www.facebook.com/examplebank"
    assert (bank["website"], bank["web_page"], bank["website_text"]) == (None, page, None)
    assert found.primitives[0].website is None
    assert found.primitives[0].attributes["web_page"] == page
    desk.reply = _bank("www.examplebank.com/; www.example.org")
    found = await desk.ask("fdic-banks", "institutions.get", cert=2)
    assert found.primitives[0].website == "https://www.examplebank.com"
    assert found.data["institution"]["website_text"] == "www.examplebank.com/; www.example.org"
    desk.reply = _bank("ask at the desk")
    found = await desk.ask("fdic-banks", "institutions.get", cert=3)
    assert found.primitives[0].website is None
    assert found.primitives[0].attributes["website_text"] == "ask at the desk"


async def test_x1_a_platform_company_keeps_its_website_in_a_register(desk: Desk) -> None:
    desk.reply = ROR | {
        "names": [{"types": ["ror_display"], "value": "Google (Example Country)"}],
        "links": [{"type": "website", "value": "https://www.google.com/"}],
    }
    found = await desk.ask("ror", "organizations.get", ror_id="0abcdefg1")
    assert found.primitives[0].website == "https://www.google.com/"
    assert found.data["record"]["web_page"] is None


@pytest.mark.parametrize(
    ("printed", "website", "web_page"),
    [
        ("https://www.google.com", "https://www.google.com", None),
        ("https://www.facebook.com/example", None, "https://www.facebook.com/example"),
    ],
)
async def test_x1_the_network_of_an_ip_address_keeps_its_own_site(
    desk: Desk, printed: str, website: str | None, web_page: str | None
) -> None:
    def reply(request: httpx.Request) -> httpx.Response:
        path = str(request.url)
        if "peeringdb.com" in path:
            row = {"name": "Example Network", "aka": "Google", "website": printed}
            return httpx.Response(200, json={"data": [row]})
        if "whois" in path:
            return httpx.Response(200, json={"data": {"records": []}})
        if "reverse-dns-ip" in path:
            return httpx.Response(200, json={"data": {"result": []}})
        return httpx.Response(200, json={"data": {"asns": ["64500"], "prefix": "192.0.2.0/24"}})

    desk.reply = reply
    found = await desk.ask("ip-company", "ip.lookup", ip="17.253.144.10")
    assert (found.data["website"], found.data["web_page"]) == (website, web_page)
    company = next(item for item in found.primitives if item.kind == "organization")
    assert (company.website, company.attributes.get("web_page")) == (website, web_page)


@pytest.mark.parametrize(
    ("provider", "capability", "options", "reply"),
    [
        (
            "brreg-enhetsregisteret",
            "companies.get",
            {"organisation_number": "900000001"},
            NORWEGIAN | {"hjemmeside": "www.instagram.com/example"},
        ),
        (
            "ror",
            "organizations.get",
            {"ror_id": "0abcdefg1"},
            ROR | {"links": [{"type": "website", "value": "https://www.instagram.com/example"}]},
        ),
        (
            "uk-findthatcharity",
            "organizations.get",
            {"orgid": "GB-CHC-100000"},
            {"name": "Example Trust", "url": "https://www.instagram.com/example"},
        ),
    ],
)
async def test_x1_a_page_on_another_site_is_no_website_in_a_register(
    desk: Desk, provider: str, capability: str, options: dict[str, Any], reply: dict[str, Any]
) -> None:
    desk.reply = reply
    found = await desk.ask(provider, capability, **options)
    page = "https://www.instagram.com/example"
    assert (found.data["record"]["website"], found.data["record"]["web_page"]) == (None, page)
    assert found.primitives[0].website is None
    assert found.primitives[0].attributes["web_page"] == page


async def test_feed_links_are_full_and_lead_to_the_page(desk: Desk) -> None:
    links = ("/news/1", "//cdn.example.com/y", "www.example.com/x", "https://example.org/z", "b")
    items = "".join(
        '<item><title>T</title><a:link xmlns:a="http://www.w3.org/2005/Atom" href="x"/>'
        f"<link>{link}</link></item>"
        for link in links
    )
    page = f'<rss version="2.0"><channel><title>Example</title>{items}</channel></rss>'
    desk.reply = httpx.Response(200, text=page)
    found = await desk.ask("feeds", "feed.read", feed="news")
    assert [entry["url"] for entry in found.data["entries"]] == [
        "https://news.example.com/news/1",
        "https://cdn.example.com/y",
        "https://www.example.com/x",
        "https://example.org/z",
        "https://news.example.com/a/b",
    ]
    assert found.primitives[0].url == "https://news.example.com/news/1"


async def test_atom_link_is_the_page_and_not_the_entry_file(desk: Desk) -> None:
    entries = (
        '<entry><id>1</id><link rel="self" href="/api/1.xml"/>'
        '<link rel="alternate" href="/1.html"/></entry>'
        '<entry><id>2</id><link rel="enclosure" href="/2.mp3"/><link href="2.html"/></entry>'
        '<entry xml:base="https://other.example.com/b/"><id>3</id><link href="3.html"/></entry>'
        '<entry><id>4</id><link rel="self" href="/api/4.xml"/></entry>'
    )
    page = f'<feed xmlns="http://www.w3.org/2005/Atom"><title>E</title>{entries}</feed>'
    desk.reply = httpx.Response(200, text=page)
    found = await desk.ask("feeds", "feed.read", feed="news")
    assert [entry["url"] for entry in found.data["entries"]] == [
        "https://news.example.com/1.html",
        "https://news.example.com/a/2.html",
        "https://other.example.com/b/3.html",
        "https://news.example.com/api/4.xml",
    ]


async def test_a_base_that_cannot_be_read_does_not_lose_the_feed(desk: Desk) -> None:
    page = (
        '<feed xmlns="http://www.w3.org/2005/Atom" xml:base="http://[bad"><title>E</title>'
        '<entry><id>1</id><title>One</title><link href="/1.html"/></entry></feed>'
    )
    desk.reply = httpx.Response(200, text=page)
    found = await desk.ask("feeds", "feed.read", feed="news")
    assert [(entry["title"], entry["url"]) for entry in found.data["entries"]] == [
        ("One", "https://news.example.com/1.html")
    ]


PAGE = "www.facebook.com/example"


async def test_x1_a_page_on_another_site_is_no_website_of_a_contractor(settings: Settings) -> None:
    desk = Desk(settings.model_copy(update={"sam_api_key": "k"}))
    desk.reply = {
        "totalRecords": 1,
        "entityData": [
            {
                "entityRegistration": {"ueiSAM": "ABCDEFGHJKL1", "legalBusinessName": "Acme LLC"},
                "coreData": {"entityInformation": {"entityURL": PAGE}},
            }
        ],
    }
    found = await desk.ask("sam-gov", "contractors.search", name="acme")
    await desk.http.close()
    [firm] = found.data["contractors"]
    assert (firm["website"], firm["web_page"], firm["website_text"]) == (None, PAGE, None)


def test_x1_a_page_on_another_site_is_no_website_of_a_public_buyer_or_a_hotel() -> None:
    buyer = uk_tenders._organization({"name": "Example Council", "details": {"url": PAGE}})
    assert (buyer["website"], buyer["web_page"]) == (None, PAGE)
    place = ("Example Inn", "1 Main St", "Lima", "OH", "45801", "")
    page, site = (
        hotel_search.Listing("list", "https://example.com", None, *place, website=text)
        for text in (PAGE, "www.example.com/inn")
    )
    row = hotel_search.row([page])
    assert (row["website"], row["web_page"]) == (None, PAGE)
    # The site of one source counts before the page of another.
    row = hotel_search.row([page, site])
    assert (row["website"], row["web_page"]) == ("www.example.com/inn", None)
