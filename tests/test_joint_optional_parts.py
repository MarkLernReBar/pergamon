"""One part of an answer fails and then comes back. Cases X5 and X7.

Most answers are made of a main read and a few extra ones. Every case here runs a real adapter
through the gateway. The extra read is refused, gone, broken or in a wrong shape. The rows that
were read must stay, the answer must say that it is incomplete, and the same call must give the
whole answer once the publisher is back.

The publishers are the made-up ones of the tests of each adapter.
"""

from __future__ import annotations

import asyncio
import gzip
import json
import os
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

sys.path.append(str(Path(__file__).parent / "providers"))

import test_asbestos_contractors as asbestos
import test_b2b_parity as b2b
import test_cms_owners as cms_owners
import test_cms_quality as cms_quality
import test_company_sites as sites
import test_connecticut_registry as connecticut
import test_credit_unions as unions
import test_epa_facilities as epa
import test_federal_grants as grants
import test_fedramp as fedramp
import test_food_plant_inspections as plants
import test_france_notices as france
import test_gleif_parents as gleif
import test_hotel_operators as chains
import test_industry_directories as directories
import test_job_boards as boards
import test_job_search as hiring
import test_job_tools as ads
import test_joint_notices as notices
import test_lobbying as lobbying
import test_nonprofit_filings as nonprofits
import test_osha_violations as osha
import test_schools as schools
import test_sec_form_adv as advisers
import test_state_events as events
import test_store_locations as stores
import test_tax_preparers as preparers
import test_texas_hotels as hotels
import test_warn_notices as layoffs
import test_wordpress_plugins as plugins

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.errors import ProviderNotConfigured, ResourceNotFound, UpstreamError
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers import (
    b2b_intelligence,
    bulk_files,
    city_demolition_permits,
    company_sites,
    hackernews,
    hotel_operators,
    ip_company,
    layoff_readers,
    nonapi,
    osha_files,
    registries,
    scholarly,
    snapshots,
    technographics,
    texas_hotels,
    transit_sources,
    warn_notices,
)
from pergamon.registry import ProviderRegistry

Handler = Callable[[httpx.Request], httpx.Response]
# What a publisher can send in place of a part. The last two have a good status.
FAILURES: dict[str, Callable[[], httpx.Response]] = {
    "403": lambda: httpx.Response(403, text="Forbidden"),
    "404": lambda: httpx.Response(404, text="Not found"),
    "500": lambda: httpx.Response(500, text="Down"),
    "a web page": lambda: httpx.Response(200, html="<html><p>Please wait</p></html>"),
    "a wrong shape": lambda: httpx.Response(200, json={"unexpected": True}),
}


@dataclass
class Case:
    name: str
    build: Callable[[Settings, HttpGateway], Any]
    publisher: Callable[[], Handler]
    call: tuple[str, str, dict[str, Any]]
    # The extra request, and the rows of the answer that do not need it.
    part: Callable[[httpx.Request], bool]
    rows: Callable[[Any], Any]
    # Failures by which this publisher says that the part does not exist.
    final: frozenset[str] = field(default=frozenset())
    # Failures that this publisher does not have, such as a 403 that means a wrong key.
    never: frozenset[str] = field(default=frozenset())


def at(text: str) -> Callable[[httpx.Request], bool]:
    return lambda request: text in str(request.url)


def of(key: str, *facts: str) -> Callable[[Any], Any]:
    """These facts of every row of a list."""
    return lambda data: [tuple(row[fact] for fact in facts) for row in data[key]]


def agencies() -> Handler:
    cms = cms_owners.Cms(**{cms_owners._ENROLLMENTS["home_health_agency"].uuid: cms_owners.PLACES})
    site = cms_owners.SITE | {"PRACTICE LOCATION TYPE": "HHA BRANCH"}
    site |= {"LOCATION OTHER TYPE TEXT": "", "TELEPHONE NUMBER": "5125550100"}
    cms.files = {
        cms_owners.HHA_NPIS: cms_owners.csv_file(
            [{"ENROLLMENT ID": cms_owners.OAK, "NPI": "1999999991"}]
        ),
        cms_owners.HHA_SITES: cms_owners.csv_file([site]),
    }
    return cms


def grants_gov() -> Handler:
    publisher = grants.Publisher()
    publisher.hits = grants._numbered(1, 2)
    publisher.records = {number: grants._record(number) for number in (1, 2)}
    return publisher


def fedramp_files() -> Handler:
    files = fedramp._files()
    return lambda request: httpx.Response(
        200, json=files[request.url.path.removeprefix(fedramp.BASE)]
    )


def meat_plants(request: httpx.Request) -> httpx.Response:
    if request.url.host == "api.fda.gov":
        return httpx.Response(200, json=plants.OPENFDA_RECALL_JSON)
    return httpx.Response(200, text=plants.FSIS_SAMPLE_CSV)


def gazette() -> Handler:
    portal = france.Portal(france.sale())
    portal.kinds = [{"familleavis": "vente", "n": 1, "a": "2026-01-02", "b": "2026-01-02"}]
    return portal


def inspections(steps: Sequence[dict[str, Any]] = ()) -> Handler:
    blobs = osha.files()
    tables = {"inspection": [osha.VISIT], "violation": osha.TOLD, "violation_event": [*steps]}

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.host != "apiprod.dol.gov":
            return osha.ranged(request, blobs)
        rows = tables[request.url.path.split("/")[-2]]
        return httpx.Response(200, json={"data": rows}) if rows else httpx.Response(204)

    return answer


def pubmed(request: httpx.Request) -> httpx.Response:
    if "esearch" in request.url.path:
        return httpx.Response(200, json={"esearchresult": {"count": "1", "idlist": ["1"]}})
    if "esummary" in request.url.path:
        paper = {"uid": "1", "title": "An example paper"}
        return httpx.Response(200, json={"result": {"uids": ["1"], "1": paper}})
    return httpx.Response(200, text="1. An example paper. We did a study.")


def stories(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("stories.json"):
        return httpx.Response(200, json=[1, 2])
    number = int(request.url.path.rsplit("/", 1)[-1].removesuffix(".json"))
    return httpx.Response(200, json={"id": number, "title": f"Story {number}", "type": "story"})


def bikes(request: httpx.Request) -> httpx.Response:
    if request.url.path == "/BikePoint/Search":
        return httpx.Response(200, json=[{"id": "BikePoints_30", "commonName": "Example Road"}])
    docks = [{"key": k, "value": "5"} for k in ("NbBikes", "NbEmptyDocks", "NbDocks")]
    return httpx.Response(200, json={"id": "BikePoints_30", "additionalProperties": docks})


def texas_files() -> Handler:
    old = ["2025-03-02", "Birch Mills", "Dallas", "x", 10, "2025-05-01", "", "Irving"]
    new = ["2026-03-02", "Oak Freight", "Dallas", "x", 20, "2026-05-01", "", "Irving"]
    files = {"listings-2025": layoffs.texas(old), "listings-2026": layoffs.texas(new)}
    return layoffs.answers(files)


def form_d(request: httpx.Request) -> httpx.Response:
    if "primary_doc.xml" in str(request.url):
        text = (
            "<edgarSubmission><primaryIssuer><entityName>Acme Labs Inc.</entityName>"
            "</primaryIssuer><offeringData><offeringSalesAmounts><totalOfferingAmount>5000000"
            "</totalOfferingAmount><totalAmountSold>100</totalAmountSold><totalRemaining>4999900"
            "</totalRemaining></offeringSalesAmounts></offeringData></edgarSubmission>"
        )
        return httpx.Response(200, content=text.encode())
    return b2b._mock_transport(request)


def two_pages(request: httpx.Request) -> httpx.Response:
    return httpx.Response(200, json=ads._lever_rows(100 if at("skip=0")(request) else 3))


def hospices() -> Handler:
    cms = cms_owners.Cms(**{cms_owners._ENROLLMENTS["hospice"].uuid: cms_owners.PLACES})
    cms.files = {
        cms_owners.HOSPICE_NPIS: cms_owners.csv_file([{"ENROLLMENT ID": "O2", "NPI": "2"}]),
        cms_owners.HOSPICE_ZIP: cms_owners.zip_file(
            Hospice_CHOW_Owners=cms_owners.csv_file(cms_owners.SOLD_BY),
            Hospice_CHOW=cms_owners.csv_file(cms_owners.SOLD, "cp1252"),
        ),
    }
    return cms


def owners_of_homes() -> Handler:
    cms = cms_owners.Cms()
    role = cms_owners.party_role(cms_owners.ELM, "203", "202", "JANE Q DOE")
    cms.files = {
        cms_owners.SERVICES_FILE: cms_owners.csv_file(
            [cms_owners.service(cms_owners.ELM, "202", "09")]
        ),
        cms_owners.ROLES_FILE: cms_owners.csv_file([role]),
    }
    return cms


def two_registers(request: httpx.Request) -> httpx.Response:
    return events.Portals()(request)


def one_town() -> Handler:
    portal = france.Portal()
    portal.towns = [{"ville": "Exempleville-sur-Mer", "numerodepartement": "62", "n": 5}]
    return portal


def demolitions(request: httpx.Request) -> httpx.Response:
    if request.url.host == "data.mo.gov":
        return httpx.Response(200, json=[{"demo_project": "1", "demolition_contractor": "Oak"}])
    if "ydr8-5enu" in request.url.path:
        return httpx.Response(200, json=[{"permit_": "B2", "contact_1_name": "BIRCH WRECKING"}])
    return httpx.Response(200, json=[])


def two_directories(settings: Settings, http: HttpGateway) -> Any:
    second = directories.table(**directories.OTHER)
    held = directories.adapter(settings, lambda _: httpx.Response(404), directories.table(), second)
    held._http = http
    return held


def smart_pages(request: httpx.Request) -> httpx.Response:
    return ads._smart(150)(request)


def ukg_pages(request: httpx.Request) -> httpx.Response:
    """A board of 60 ads in pages of 50."""
    if request.method != "POST":
        row = {"Id": request.url.params["opportunityId"], "Title": "Cook"}
        ad = json.dumps(row | {"Description": boards.SPLUNK})
        text = f"<script>new US.CandidateOpportunityDetail({ad});</script>"
        return httpx.Response(200, text=text)
    skip = json.loads(request.content)["opportunitySearch"]["Skip"]
    rows = [{"Id": f"u{n}", "Title": f"Cook {n}"} for n in range(skip, min(60, skip + 50))]
    return httpx.Response(200, json={"opportunities": rows, "totalCount": 60})


def large_oracle(request: httpx.Request) -> httpx.Response:
    """A board too long to list, which is searched for the words of the question."""
    if request.url.path.endswith("Details"):
        return boards._oracle(request)
    rows = [{"Id": "5", "Title": "Security Analyst"}] + [
        {"Id": str(n), "Title": "Cook"} for n in range(100, 199)
    ]
    found = {"TotalJobsCount": 900, "requisitionList": rows}
    return httpx.Response(200, json={"items": [found]})


def ashby_beside_lever(request: httpx.Request) -> httpx.Response:
    return boards._ashby(boards.SPLUNK)(request)


def old_texas(request: httpx.Request) -> httpx.Response:
    if request.url.host == "data.texas.gov":
        rows = [("2019-12-02", "Elm Foods"), ("2025-12-02", "Elm Foods")]
        return httpx.Response(200, content=layoffs.texas_table(*rows))
    year = re.search(r"20\d\d", request.url.path.rsplit("/", 1)[-1])
    row = [f"{year[0]}-03-02", "Birch Mills", "Dallas", "x", 10] if year else []
    return httpx.Response(200, content=layoffs.texas([*row, f"{year[0]}-05-01", "", "Irving"]))


def north_carolina(request: httpx.Request) -> httpx.Response:
    year = "2025" if "2025" in str(request.url) else "2026"
    page = layoffs.table(
        list(layoff_readers._NC_COLUMNS.values()),
        ["Wake", "1", f"{year}-03-02", f"{year}-03-02", f"{year}-05-01", f"Birch {year}"]
        + ["Closure", "40", "1 Elm St", "Raleigh"],
    )
    return httpx.Response(200, text=page)


def florida(request: httpx.Request) -> httpx.Response:
    year = request.url.params["year"]
    head = ["Company Name", "State Notification Date", "Layoff Date", "Employees Affected"]
    row = [f"<b>Birch {year}</b><br>9 Mill Rd<br>TAMPA, FL", f"03-02-{year[2:]}"]
    row += [f"05-01-{year[2:]}", "68", "Food"]
    page = layoffs.table([*head, "Industry"], ["1 2", "", "", "", ""], row)
    return httpx.Response(200, text=page)


def iowa(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("notices"):
        link = '<a href="/media/2/download">WARN Event Log</a>'
        return httpx.Response(200, text=link)
    heads = ["Company", "City", "County", "Notice Type", "Notice Date", "Layoff Date", "Industry"]
    row = ["Ames", "Story", "Closing", date(2026, 3, 2), date(2026, 5, 2), "Food", "1 Elm St", 4]
    if "/media/2/" in request.url.path:
        heads += ["Street Address", "Number of Employees Affected"]
        return httpx.Response(200, content=layoffs.workbook("WARN Log", heads, ["Birch", *row]))
    heads += ["Address ", "Emp #"]
    row[3] = date(2026, 3, 9)
    return httpx.Response(200, content=layoffs.workbook("2026", heads, ["Oak", *row]))


def private_equity(request: httpx.Request) -> httpx.Response:
    if request.url.path.endswith("manifest.json"):
        return httpx.Response(200, json=advisers.INDEX)
    if request.url.path.endswith(".xml.gz"):
        firms = [advisers.firm(n, f"Sample {n}", n * 10**8, n * 10**8) for n in (21, 33)]
        return httpx.Response(200, content=advisers.feed(firms))
    number = int(request.url.path.rsplit("/", 1)[1].removesuffix(".pdf"))
    one = advisers.fund(1000000 + number, "Sample Fund", "private_equity", "$ 5,000,000")
    return httpx.Response(200, content=advisers.report([one], crd=number))


def first_of(module: Any) -> Callable[[Settings, HttpGateway], Any]:
    return lambda settings, http: module.build_adapters(settings, http)[0]


PRACTICE = {"state": "OH", "specialty": "orthopedics"}
YEARLY = {"trend_step": "year", "trend_points": 2}
LEVER = {"board": "lever", "account": "bramblewick"}
SALES = {"facility_type": "hospice", "include_details": True}
HHA = {"facility_type": "home_health_agency", "state": "TX", "include_details": True}
WINDOW = {"notice_from": "2025-01-01", "notice_to": "2026-12-20"}
# A crawl without this file, or a file that lists nothing, counts as an empty crawl.
EMPTY = frozenset({"404", "a wrong shape"})
CASES = [
    Case(
        "cms_owners: the extra NPIs of a facility",
        first_of(cms_owners),
        agencies,
        ("cms-ownership", "facilities.search", HHA),
        at(cms_owners.HHA_NPIS),
        of("facilities", "enrollment_id", "other_addresses"),
    ),
    Case(
        "cms_owners: the date of the file",
        first_of(cms_owners),
        cms_owners.Cms,
        ("cms-ownership", "owners.search", {"facility_type": "nursing_home", "owner": "example"}),
        at("dataset-resources"),
        lambda data: data["owners"],
    ),
    Case(
        "cms_quality: the date of the file",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", "facilities.search", {"facility_type": "hospital"}),
        at("dataset-resources"),
        lambda data: data["facilities"],
    ),
    Case(
        "cms_quality: the practices of a clinician",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.CLINICIANS, {"npi": "1000000000"}),
        at(cms_quality.module._GROUPS.uuid),
        of("clinicians", "name", "medicare_patients"),
    ),
    Case(
        "cms_quality: the patients of each member",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.MEMBERS, {"pac_id": "345000001", "limit": 2}),
        at(cms_quality.module._VOLUME.uuid),
        of("clinicians", "npi", "name"),
    ),
    Case(
        "connecticut_registry: the principals of a business",
        first_of(connecticut),
        connecticut.Portal,
        ("connecticut-registry", "businesses.search", {"name": "oak", "include_details": True}),
        at(connecticut.module.PRINCIPALS),
        of("businesses", "name", "registry_key"),
    ),
    Case(
        "connecticut_registry: the old names of a business",
        first_of(connecticut),
        connecticut.Portal,
        ("connecticut-registry", "businesses.get", {"business_id": connecticut.key(1)}),
        at(connecticut.module.NAMES),
        lambda data: (data["business"]["name"], data["business"]["filings"]),
    ),
    Case(
        "credit_unions: the year before",
        first_of(unions),
        unions.Site,
        ("ncua-credit-unions", "institutions.search", {"name": "oak tree"}),
        at("2025-09"),
        of("institutions", "charter_number", "name"),
    ),
    Case(
        "epa_facilities: the area of a water system",
        first_of(epa),
        epa.Epa,
        ("epa-facilities", "water_systems.search", {"state": "OH"}),
        at("geographic_area"),
        of("water_systems", "name"),
    ),
    Case(
        "federal_grants: the page of one opportunity",
        first_of(grants),
        grants_gov,
        ("grants-gov", "opportunities.search", {}),
        lambda request: at("fetchOpportunity")(request) and b"2" in request.content,
        of("opportunities", "opportunity_id", "title"),
    ),
    Case(
        "fedramp: the older file",
        first_of(fedramp),
        fedramp_files,
        ("fedramp-marketplace", "products.search", {"query": "okta"}),
        at(fedramp.OLDER),
        of("products", "fedramp_id", "certification_class"),
        final=frozenset({"404"}),
    ),
    Case(
        "food_plant_inspections: the recalls of the FDA",
        lambda settings, http: plants.FoodPlantInspectionsAdapter(settings, http),
        lambda: meat_plants,
        ("food-plant-inspections", "establishments.search", {"company_name": "Elmbrook"}),
        at("api.fda.gov"),
        of("establishments", "company", "establishment_number"),
    ),
    Case(
        "france_notices: the day of the newest issue",
        first_of(france),
        gazette,
        ("france-bodacc", "notices.search", {"department": "69"}),
        lambda request: at("max%28dateparution%29")(request) and not at("group_by")(request),
        lambda data: data["notices"],
    ),
    Case(
        "france_notices: the count by kind",
        first_of(france),
        gazette,
        ("france-bodacc", "companies.get", {"siren": "100000009"}),
        at("group_by=familleavis"),
        lambda data: data["notices"],
    ),
    Case(
        "nonprofit_filings: one tax return",
        first_of(nonprofits),
        nonprofits.Bucket,
        ("nonprofit-filings", "filings.search", {"ein": nonprofits.OAK, "all_years": True}),
        at(nonprofits.OAK_PRIOR),
        of("filings", "object_id", "ein", "tax_year"),
    ),
    Case(
        "osha_violations: the years before 2016",
        lambda settings, http: osha.osha.OshaViolationsAdapter(settings, http),
        inspections,
        (
            "osha-violations",
            "inspections.search",
            {"company_name": "acme roofing", "state": "OH", "opened_from": "2010-01-01"},
        ),
        at("apiprod.dol.gov"),
        lambda data: data["inspections"],
    ),
    Case(
        "scholarly: the summaries of PubMed",
        lambda settings, http: scholarly.PubMedAdapter(http),
        lambda: pubmed,
        ("pubmed", "articles.search", {"query": "example"}),
        at("esummary"),
        lambda data: data["ids"],
    ),
    Case(
        "scholarly: the abstract of a paper",
        lambda settings, http: scholarly.PubMedAdapter(http),
        lambda: pubmed,
        ("pubmed", "articles.get", {"pmid": "1"}),
        at("efetch"),
        lambda data: data["summary"],
    ),
    Case(
        "schools: the version of the source",
        first_of(schools),
        schools.Site,
        ("us-schools", "districts.search", {"state": "OH"}),
        at("api-changes"),
        lambda data: data["districts"],
    ),
    Case(
        "sec_form_adv: the entry in the lists",
        lambda settings, http: advisers.SecFormAdvAdapter(settings, http),
        lambda: advisers.publisher,
        ("sec-form-adv", "advisers.funds", {"crd_number": "11"}),
        at("manifest.json"),
        lambda data: data["funds"],
    ),
    Case(
        "store_locations: the other names of a brand",
        first_of(stores),
        stores.Source,
        ("all-the-places", "brands.search", {"query": "taco barn"}),
        at("nsi.json"),
        lambda data: (data["brands"][0]["brand"], data["brands"][0]["locations"]),
    ),
    Case(
        "store_locations: one crawler of a brand",
        first_of(stores),
        stores.Source,
        ("all-the-places", "locations.search", {"brand": "Pump King", "country": "US"}),
        at("pumps_us"),
        lambda data: data["brand"],
        final=frozenset({"404"}),
    ),
    Case(
        "tax_preparers: the file of one state",
        first_of(preparers),
        lambda: preparers.Site(other=preparers._pack([preparers._row("Teal", state="OH")])),
        ("irs-tax-preparers", preparers.AREAS, {"group_by": "state"}),
        at("ohio"),
        lambda data: [row["preparers"] for row in data["areas"] if row["state"] == "DE"],
    ),
    Case(
        "transit_sources: the docks of a bike point",
        lambda settings, http: transit_sources.TflAdapter(http),
        lambda: bikes,
        ("tfl", "bikepoints.search", {"query": "example"}),
        at("BikePoints_30"),
        of("bike_points", "id", "name"),
    ),
    Case(
        "hackernews: one story of a feed",
        lambda settings, http: hackernews.HackerNewsAdapter(http),
        lambda: stories,
        ("hackernews", "feed.list", {"feed": "top"}),
        at("/item/2.json"),
        lambda data: data["items"][:1],
        final=frozenset({"404"}),
    ),
    Case(
        "warn_notices: the page of one notice",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: layoffs.joblink,
        ("warn-notices", "layoffs.search", {"states": ["KS"], **WINDOW}),
        at("warn_lookups/1"),
        of("notices", "company", "city"),
    ),
    Case(
        "layoff_readers: one more year",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        texas_files,
        ("warn-notices", "layoffs.search", {"states": ["TX"], **WINDOW}),
        at("listings-2025"),
        lambda data: [row for row in data["notices"] if row["company"] == "Oak Freight"],
        final=frozenset({"404"}),
    ),
    Case(
        "lobbying: the second page",
        first_of(lobbying),
        lambda: lobbying.Register(lobbying._many(30)),
        ("us-lobbying", "firms.clients", {"firm": "Birch", "year": 2026, "quarter": 3}),
        at("page=2"),
        lambda data: data["firm"] if "firm" in data else None,
    ),
    Case(
        "job_search: one search of ads",
        first_of(hiring),
        lambda: lambda request: hiring.ALL[request.url.host],
        ("job-ad-tools", "employers.search", {"role": "security engineer", "product": "Splunk"}),
        at("himalayas.app"),
        lambda data: [r["company"] for r in data["employers"] if r["company"] != "Thistledown"],
    ),
    Case(
        "job_tools: the second page of a board",
        first_of(ads),
        lambda: two_pages,
        ("job-ad-tools", ads.MENTIONED, LEVER),
        at("skip=100"),
        of("products", "product", "how_named"),
    ),
    Case(
        "job_tools: one ad",
        first_of(ads),
        lambda: ads._smart(3),
        ("job-ad-tools", ads.MENTIONED, ads.SMART),
        at("postings/1"),
        of("products", "product", "how_named"),
        final=frozenset({"404"}),
    ),
    Case(
        "wordpress_plugins: the downloads of a plugin",
        first_of(plugins),
        plugins.Site,
        ("wordpress-plugins", "plugins.get", {"plugin": "slotly"}),
        at("downloads.php"),
        lambda data: data["active_installs"],
    ),
    Case(
        "wordpress_plugins: the themes of a maker",
        first_of(plugins),
        plugins.Site,
        ("wordpress-plugins", "makers.get", {"maker": "slotmakers"}),
        at("query_themes"),
        lambda data: data["plugins"],
    ),
    Case(
        "b2b_intelligence: the amounts of an offering",
        lambda settings, http: b2b_intelligence.SecFormDAdapter(settings, http),
        lambda: form_d,
        ("sec-form-d", "offerings.search", {"query": "Acme Labs"}),
        at("primary_doc.xml"),
        lambda data: data["total_hits"],
    ),
    Case(
        "ip_company: the host names of an address",
        lambda settings, http: ip_company.IpCompanyAdapter(http),
        lambda: b2b._mock_transport,
        ("ip-company", "ip.lookup", {"ip": "17.253.144.10"}),
        at("reverse-dns-ip"),
        lambda data: data["organization"],
    ),
    Case(
        "ip_company: the profile of the network",
        lambda settings, http: ip_company.IpCompanyAdapter(http),
        lambda: b2b._mock_transport,
        ("ip-company", "ip.lookup", {"ip": "17.253.144.10"}),
        at("peeringdb.com"),
        lambda data: (data["organization"], data["rdns_hosts"]),
    ),
    Case(
        "technographics: the mail servers of a domain",
        lambda settings, http: technographics.DnsTechAdapter(http),
        lambda: b2b._mock_transport,
        ("dns-tech", "records.inspect", {"domain": "acme.com"}),
        at("type=MX"),
        lambda data: (data["ns_hosts"], data["dmarc_policy"]),
    ),
    Case(
        "asbestos_contractors: the list of one state",
        first_of(asbestos.module),
        asbestos.States,
        ("asbestos-contractors", "contractors.search", {"active_only": False}),
        at("www.dir.ca.gov"),
        lambda data: [row for row in data["contractors"] if row["licensing_state"] != "CA"],
    ),
    Case(
        "city_demolition_permits: the table of one place",
        lambda settings, http: city_demolition_permits.CityDemolitionPermitsAdapter(http),
        lambda: demolitions,
        ("city-demolition-permits", "permits.search", {}),
        at("data.mo.gov"),
        lambda data: [r for r in data["permits"] if r["jurisdiction"] == "chicago"],
    ),
    Case(
        "industry_directories: one of two directories",
        two_directories,
        lambda: directories.two_hosts(set()),
        ("industry-directories", directories.SEARCH, {"industry": "electricians"}),
        at("second.example.com"),
        lambda data: [r["name"] for r in data["listings"] if r["directory"] == "ex-electricians"],
    ),
    Case(
        "gleif_parents: the last parent",
        lambda settings, http: registries.GLEIFAdapter(http),
        lambda: lambda r: gleif._subsidiary_routes().get(r.url.path, httpx.Response(404)),
        ("gleif", "lei-records.parents", {"lei": gleif.CHILD}),
        at("ultimate-parent-relationship"),
        lambda data: data["direct_parent"],
    ),
    Case(
        "schools: the poverty of the districts of a state",
        first_of(schools),
        schools.Site,
        ("us-schools", "districts.search", {"state": "OH"}),
        at("saipe"),
        of("districts", "name"),
    ),
    Case(
        "connecticut_registry: the people of one business",
        first_of(connecticut),
        connecticut.Portal,
        ("connecticut-registry", "businesses.get", {"business_id": connecticut.key(1)}),
        at(connecticut.module.PRINCIPALS),
        lambda data: (data["business"]["name"], data["business"]["filings"]),
    ),
    Case(
        "connecticut_registry: the filings of one business",
        first_of(connecticut),
        connecticut.Portal,
        ("connecticut-registry", "businesses.get", {"business_id": connecticut.key(1)}),
        at(connecticut.module.FILINGS),
        lambda data: (data["business"]["name"], data["business"]["principals"]),
    ),
    Case(
        "osha_violations: the history of an old case",
        lambda settings, http: osha.osha.OshaViolationsAdapter(settings, http),
        lambda: inspections(steps=[osha.step("01001", "Z", "2013-05-01", "4500.50")]),
        ("osha-violations", "inspections.get", {"activity_nr": str(osha.VISIT["activity_nr"])}),
        at("/violation_event/"),
        lambda data: data["inspection"]["violation_count"],
        never=frozenset({"403"}),
    ),
    Case(
        "osha_violations: the history of a case in the file",
        lambda settings, http: osha.osha.OshaViolationsAdapter(settings, http),
        lambda: inspections(
            steps=[osha.step("01001", "Z", "2026-05-01", "4500.50", activity_nr=700000001)]
        ),
        ("osha-violations", "inspections.get", {"activity_nr": "700000001"}),
        at("/violation_event/"),
        lambda data: data["inspection"]["violation_count"],
    ),
    Case(
        "epa_facilities: the names of the industry codes",
        first_of(epa),
        epa.Epa,
        ("epa-facilities", "contacts.search", {}),
        at("naics_codes"),
        of("plants", "name", "contacts"),
    ),
    Case(
        "epa_facilities: the contacts of one site",
        first_of(epa),
        epa.Epa,
        ("epa-facilities", "facilities.get", {"facility_id": "110000000001"}),
        at("water_system"),
        lambda data: data["violations"],
    ),
    Case(
        "credit_unions: one quarter of the trend",
        first_of(unions),
        unions.Site,
        ("ncua-credit-unions", "institutions.get", {"charter_number": 101} | YEARLY),
        at("2025-09"),
        lambda data: data["institution"]["name"],
    ),
    Case(
        "cms_quality: the place where a practice sees patients",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.PRACTICES, PRACTICE),
        at(cms_quality.module._SERVICES.uuid),
        of("practices", "name", "clinicians"),
    ),
    Case(
        "cms_quality: the extra NPIs of a practice",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.PRACTICES, PRACTICE),
        at("Additional%20NPIs"),
        of("practices", "name", "clinicians"),
    ),
    Case(
        "cms_quality: the addresses of a practice",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.PRACTICES, PRACTICE),
        at("Address.csv"),
        of("practices", "name", "clinicians"),
    ),
    Case(
        "cms_owners: the owners on both sides of a sale",
        first_of(cms_owners),
        hospices,
        ("cms-ownership", "ownership_changes.search", SALES),
        at(cms_owners.HOSPICE_NPIS),
        of("changes", "facility", "effective_date"),
    ),
    Case(
        "sec_form_adv: the report of one adviser",
        lambda settings, http: advisers.SecFormAdvAdapter(settings, http),
        lambda: private_equity,
        ("sec-form-adv", "advisers.search", {"fund_type": "private_equity"}),
        at("/21.pdf"),
        lambda data: [row for row in data["advisers"] if row["crd_number"] == "33"],
    ),
    Case(
        "hotel_operators: the list of one chain",
        lambda settings, http: hotels.HotelOperatorsAdapter(http),
        chains.Publisher,
        ("hotel-operators", "operators.search", {}),
        at("output/sonesta"),
        lambda data: data["operators"][0]["operator_domain"],
        final=frozenset({"404"}),
    ),
    Case(
        "nonprofit_filings: the state of one organization",
        first_of(nonprofits),
        nonprofits.Bucket,
        ("nonprofit-filings", "filings.search", {"name": "housing", "state": "NM"}),
        at(nonprofits.PINE_NOW),
        lambda data: [row["ein"] for row in data["filings"] if row["ein"] == nonprofits.FIR],
    ),
    Case(
        "lobbying: whether a name is in the register at all",
        first_of(lobbying),
        lambda: lobbying.Register([lobbying._filing(1, "Birch", "Acme", 10_000, year=2019)]),
        ("us-lobbying", "clients.get", {"company": "Acme"}),
        at("/clients/"),
        lambda data: data["company"] is None,
    ),
    Case(
        "layoff_readers: every file of Texas",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: old_texas,
        ("warn-notices", "layoffs.search", {"states": ["TX"], **WINDOW}),
        at("twc.texas.gov"),
        lambda data: bool(data["notices"]),
    ),
    Case(
        "layoff_readers: the older table of Texas",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: old_texas,
        (
            "warn-notices",
            "layoffs.search",
            {"states": ["TX"], "notice_from": "2019-01-01", "notice_to": "2020-12-31"},
        ),
        at("data.texas.gov"),
        lambda data: [row for row in data["notices"] if row["company"] == "Birch Mills"],
    ),
    Case(
        "layoff_readers: the older list of North Carolina",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: north_carolina,
        ("warn-notices", "layoffs.search", {"states": ["NC"], **WINDOW}),
        at("2025"),
        lambda data: [row for row in data["notices"] if row["company"] == "Birch 2026"],
        final=frozenset({"404"}),
    ),
    Case(
        "layoff_readers: the older list of Florida",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: florida,
        ("warn-notices", "layoffs.search", {"states": ["FL"], **WINDOW}),
        at("year=2025"),
        lambda data: [row for row in data["notices"] if row["company"] == "Birch 2026"],
    ),
    Case(
        "layoff_readers: the first notices of Iowa",
        lambda settings, http: warn_notices.WarnNoticesAdapter(settings, http),
        lambda: iowa,
        ("warn-notices", "layoffs.search", {"states": ["IA"], **WINDOW}),
        at("/media/1190/"),
        lambda data: [row for row in data["notices"] if row["company"] == "Birch"],
    ),
    Case(
        "job_tools: the second page of a list of titles",
        first_of(ads),
        lambda: smart_pages,
        ("job-ad-tools", ads.MENTIONED, ads.SMART | {"max_ads": 1}),
        at("offset=100"),
        lambda data: bool(data["products"]),
    ),
    Case(
        "job_tools: the second page of a hosted board",
        first_of(ads),
        lambda: ukg_pages,
        ("job-ad-tools", ads.MENTIONED, {"board": "ukg", "account": boards.UKG, "max_ads": 1}),
        lambda request: request.method == "POST" and b'"Skip":50' in request.content,
        lambda data: data["ads_read"],
    ),
    Case(
        "job_tools: a search for one product on a hosted board",
        first_of(ads),
        lambda: large_oracle,
        (
            "job-ad-tools",
            ads.MENTIONED,
            {"account": "abcd.fa.us2/CX_1", "products": ["Splunk", "Okta"], "max_ads": 1},
        ),
        at("Okta"),
        of("products", "product", "how_named"),
    ),
    Case(
        "job_tools: a search for one product on Workday",
        first_of(ads),
        lambda: ads._workday([]),
        ("job-ad-tools", ads.MENTIONED, ads.WORKDAY | {"products": ["Splunk", "Okta"]}),
        lambda request: b'"Okta"' in request.content,
        lambda data: data["products"][0]["product"],
    ),
    Case(
        "job_tools: one board that may have the name too",
        first_of(ads),
        lambda: ashby_beside_lever,
        ("job-ad-tools", ads.MENTIONED, {"company": "Bramblewick, Inc."}),
        at("api.lever.co"),
        of("products", "product", "how_named"),
        never=frozenset({"404"}),
    ),
    Case(
        "cms_owners: the further facts about each owner",
        first_of(cms_owners),
        owners_of_homes,
        (
            "cms-ownership",
            "owners.search",
            {"facility_type": "nursing_home", "owner": "example", "include_details": True},
        ),
        at(cms_owners.SERVICES_FILE),
        of("owners", "owner", "role"),
    ),
    Case(
        "cms_owners: the other addresses of a facility",
        first_of(cms_owners),
        agencies,
        ("cms-ownership", "facilities.search", HHA),
        at(cms_owners.HHA_SITES),
        of("facilities", "enrollment_id", "other_npis"),
    ),
    Case(
        "cms_quality: the practices of each member",
        first_of(cms_quality.module),
        cms_quality.Cms,
        ("cms-provider-metrics", cms_quality.MEMBERS, {"pac_id": "345000001", "limit": 2}),
        at("%5Bpath%5D=Individual+NPI"),
        of("clinicians", "npi", "medicare_patients"),
    ),
    Case(
        "cms_quality: the payments of a practice",
        first_of(cms_quality.module),
        cms_quality.Cms,
        (
            "cms-provider-metrics",
            cms_quality.PRACTICES,
            {"query": "buckeye", "include_payments": True},
        ),
        at(cms_quality.module._VOLUME.uuid),
        of("practices", "name", "clinicians"),
    ),
    Case(
        "france_notices: the newest issue beside a company",
        first_of(france),
        gazette,
        ("france-bodacc", "companies.get", {"siren": "100000009"}),
        at("max%28dateparution%29"),
        lambda data: data["notices"],
    ),
    Case(
        "france_notices: the newest issue beside a town without notices",
        first_of(france),
        one_town,
        ("france-bodacc", "notices.search", {"town": "Exempleville"}),
        at("max%28dateparution%29"),
        lambda data: data["other_towns_left_out"],
    ),
    Case(
        "state_events: the register of one state",
        first_of(events),
        lambda: two_registers,
        ("state-company-registers", events.EVENTS, {"event": "merger"}),
        at(events.NY_FILINGS),
        lambda data: [row for row in data["events"] if row["register_state"] == "CO"],
    ),
    Case(
        "wordpress_plugins: the tags that are like another",
        first_of(plugins),
        plugins.Site,
        ("wordpress-plugins", "plugins.search", {"tag": "booking"}),
        at("hot_tags"),
        lambda data: data["plugins"],
    ),
    Case(
        "wordpress_plugins: the versions in use",
        first_of(plugins),
        plugins.Site,
        ("wordpress-plugins", "plugins.get", {"plugin": "slotly"}),
        at("/stats/plugin/1.0/slotly"),
        lambda data: data["active_installs"],
    ),
    Case(
        "store_locations: the counts of one crawl",
        first_of(stores),
        stores.Source,
        ("all-the-places", "brands.search", {"query": "taco barn"}),
        at(f"{stores.RUNS[0]}/stats/_insights"),
        lambda data: data["brands"][0]["brand"],
        final=EMPTY,
    ),
    Case(
        "store_locations: the crawlers of one crawl",
        first_of(stores),
        stores.Source,
        ("all-the-places", "brands.search", {"query": "taco barn"}),
        at(f"{stores.RUNS[0]}/stats/_results"),
        lambda data: data["brands"][0]["brand"],
        never=EMPTY,
    ),
    Case(
        "store_locations: the older crawls",
        first_of(stores),
        stores.Source,
        ("all-the-places", "brands.search", {"query": "taco barn"}),
        at(f"{stores.OLD}/stats"),
        lambda data: data["brands"][0]["brand"],
        never=EMPTY,
    ),
]


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    """The days of the made-up records, and no waiting."""
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_, **__: 0.0)
    monkeypatch.setattr(bulk_files, "_HOLE_SECONDS", 0.0, raising=False)
    monkeypatch.setattr(unions.credit_unions, "_today", lambda: date(2027, 1, 4))
    monkeypatch.setattr(grants.federal_grants, "_today", lambda: grants.TODAY)
    monkeypatch.setattr(lobbying.lobbying, "_today", lambda: date(2026, 11, 20))
    monkeypatch.setattr(plugins.wordpress_plugins, "_today", lambda: plugins.TODAY)
    monkeypatch.setattr(connecticut.module, "_MAILBOXES", frozenset({"mail.example.org"}))
    monkeypatch.setattr(advisers.form_adv_lists, "LEAST_ADVISERS", 1)
    monkeypatch.setattr(stores.store_locations, "_RECENT_RUNS", 4)
    monkeypatch.setattr(events.module, "datetime", events.Clock)


class Publisher:
    """The made-up publisher of a case, with one part that can be broken."""

    def __init__(self, reply: Handler, part: Callable[[httpx.Request], bool]) -> None:
        self.reply, self.part = reply, part
        self.failure: Callable[[], httpx.Response] | None = None
        self.asked = self.refused = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.asked += 1
        if self.failure and self.part(request):
            self.refused += 1
            return self.failure()
        return self.reply(request)


def gateway_for(settings: Settings, build: Any, publisher: Any) -> tuple[Gateway, HttpGateway]:
    keys = {"contact_email": "admin@example.org", "dol_api_key": osha.KEY}
    settings = settings.model_copy(update=keys)
    http = HttpGateway(settings, transport=httpx.MockTransport(publisher), resolve_dns=False)
    registry = ProviderRegistry([build(settings, http)])
    return Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache()), http


def incomplete(answer: ExecuteResponse) -> bool:
    return answer.partial or answer.provenance.failed_reads > 0


@pytest.mark.parametrize(
    ("case", "failure"),
    [
        pytest.param(case, failure, id=f"{case.name}-{failure}")
        for case in CASES
        for failure in FAILURES
        if failure not in case.never
    ],
)
async def test_x5_a_failed_part_is_told_and_comes_back(
    settings: Settings, case: Case, failure: str
) -> None:
    provider, capability, options = case.call
    call = ExecuteRequest(provider=provider, capability=capability, options=options)
    publisher = Publisher(case.publisher(), case.part)
    gateway, http = gateway_for(settings, case.build, publisher)
    publisher.failure = FAILURES[failure]
    part = await gateway.execute(call, request_id="x5")
    assert publisher.refused, "The part was never asked for"
    final = failure in case.final
    assert incomplete(part) is not final

    publisher.failure = None
    if final:  # The publisher answered, so the answer may be kept.
        gateway, _ = gateway_for(settings, case.build, publisher)
    whole = await gateway.execute(call, request_id="x5")
    assert not whole.provenance.cache_hit and not incomplete(whole)
    assert case.rows(whole.data) and case.rows(part.data) == case.rows(whole.data)
    # A reader can tell the two answers apart.
    assert part.data != whole.data

    publisher.asked = 0
    again = await gateway.execute(call, request_id="x5")
    assert again.provenance.cache_hit and publisher.asked == 0 and again.data == whole.data
    await http.close()


STORM_FILE = "StormEvents_details-ftp_v1.0_d2025_c20261215.csv.gz"


def storms(request: httpx.Request) -> httpx.Response:
    if not request.url.path.endswith(".gz"):
        return httpx.Response(200, html=f'<a href="{STORM_FILE}">file</a>')
    row = dict.fromkeys(nonapi.STORM_COLUMNS, "1") | {"STATE": "OHIO", "EVENT_TYPE": "Hail"}
    lines = [",".join(row), ",".join(row.values())]
    return httpx.Response(200, content=gzip.compress("\n".join(lines).encode()))


def osha_files_only(request: httpx.Request) -> httpx.Response:
    return osha.ranged(request, osha.files())


HELD: dict[str, tuple[Any, Any, Handler, tuple[str, str, dict[str, Any]]]] = {
    "osha_files": (
        osha_files,
        lambda settings, http: osha.osha.OshaViolationsAdapter(settings, http),
        osha_files_only,
        ("osha-violations", "inspections.search", {"state": "OH"}),
    ),
    "lobbying": (
        lobbying.lobbying,
        first_of(lobbying),
        lobbying.Register(lobbying._many(3)),
        ("us-lobbying", "firms.clients", {"firm": "Birch", "year": 2026, "quarter": 3}),
    ),
    "texas_hotels": (
        texas_hotels,
        lambda settings, http: hotels.HotelOperatorsAdapter(http),
        lambda request: hotels.Texas()(request),
        ("hotel-operators", "hotels.search", {"state": "TX", "name": "Courtyard Example City"}),
    ),
    "the list of storm files": (
        nonapi,
        lambda settings, http: nonapi.NoaaStormEventsAdapter(http),
        storms,
        ("noaa-storm-events", "events.search", {"year": 2025}),
    ),
    "the table of storms": (
        snapshots,
        lambda settings, http: nonapi.NoaaStormEventsAdapter(http),
        storms,
        ("noaa-storm-events", "events.search", {"year": 2025}),
    ),
}


@pytest.mark.parametrize("name", HELD)
async def test_x7_a_value_that_an_adapter_holds_has_the_time_of_its_read(
    settings: Settings, monkeypatch: pytest.MonkeyPatch, name: str
) -> None:
    module, build, reply, (provider, capability, options) = HELD[name]
    monkeypatch.setattr(nonapi, "_STORM_INDEX", {})
    monkeypatch.setattr(snapshots, "_CACHE", {})
    first_read = datetime.now(UTC) - timedelta(minutes=50)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return first_read

    publisher = Publisher(reply, lambda request: False)
    gateway, http = gateway_for(settings, build, publisher)
    call = ExecuteRequest(
        provider=provider, capability=capability, options=options, cache_ttl_seconds=0
    )
    with monkeypatch.context() as patch:
        patch.setattr(module, "datetime", Clock)
        fresh = await gateway.execute(call, request_id="x7")
    assert publisher.asked and fresh.provenance.fetched_at > first_read
    if name == "the list of storm files":  # The table itself reports its own age.
        snapshots._CACHE.clear()
    publisher.asked = 0
    later = await gateway.execute(call, request_id="x7")
    assert later.provenance.oldest_read_at == first_read
    # An answer without any request is as old as what was held.
    if not publisher.asked:
        assert later.provenance.fetched_at == first_read
    await http.close()


async def test_x5_a_page_that_is_no_answer_is_not_held(settings: Settings) -> None:
    """The adapters below once kept such a page for hours, so a call could not recover."""
    register = Publisher(lobbying.Register(lobbying._many(3)), at("filings"))
    options = {"firm": "Birch", "year": 2026, "quarter": 3}
    gateway, http = gateway_for(settings, first_of(lobbying), register)
    call = ExecuteRequest(provider="us-lobbying", capability="firms.clients", options=options)
    register.failure = FAILURES["a wrong shape"]
    with pytest.raises(UpstreamError):
        await gateway.execute(call, request_id="x5")
    register.failure = None
    assert not incomplete(await gateway.execute(call, request_id="x5"))
    await http.close()


async def test_x5_a_second_read_that_is_gone_does_not_deny_the_record(settings: Settings) -> None:
    """The visit was read. Its violations answer 404, so they are unknown and it still exists."""
    api = at("apiprod.dol.gov")
    publisher = Publisher(inspections(), lambda r: api(r) and "/violation/" in r.url.path)
    publisher.failure = FAILURES["404"]
    gateway, http = gateway_for(settings, HELD["osha_files"][1], publisher)
    call = ExecuteRequest(
        provider="osha-violations",
        capability="inspections.get",
        options={"activity_nr": str(osha.VISIT["activity_nr"])},
    )
    part = await gateway.execute(call, request_id="x5")
    assert incomplete(part) and part.data["inspection"]["violations_known"] is False
    publisher.failure = None
    whole = await gateway.execute(call, request_id="x5")
    assert not incomplete(whole) and whole.data["inspection"]["violation_count"] == 2
    await http.close()


async def test_x5_no_board_is_not_a_finding_while_a_board_is_silent(settings: Settings) -> None:
    """Already correct for a name. One board did not answer, so the company may have one there."""
    publisher = Publisher(lambda request: httpx.Response(404), at("lever"))
    publisher.failure = FAILURES["403"]
    gateway, http = gateway_for(settings, first_of(ads), publisher)
    call = ExecuteRequest(
        provider="job-ad-tools", capability=ads.MENTIONED, options={"company": "Bramblewick"}
    )
    with pytest.raises(UpstreamError, match="did not answer") as error:
        await gateway.execute(call, request_id="x5")
    assert not isinstance(error.value, ResourceNotFound)
    publisher.failure = None
    with pytest.raises(ResourceNotFound):
        await gateway.execute(call, request_id="x5")
    await http.close()


async def test_rows_read_earlier_keep_their_time_when_older_years_are_added(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The second call reads more of the file and joins it to what is already held."""
    first_read = datetime.now(UTC) - timedelta(minutes=50)

    class Clock(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> datetime:
            return first_read

    publisher = Publisher(inspections(), at("OSHA_violation.zip"))
    gateway, http = gateway_for(settings, HELD["osha_files"][1], publisher)

    def visit(number: str) -> ExecuteRequest:
        options = {"activity_nr": number}
        return ExecuteRequest(
            provider="osha-violations", capability="inspections.get", options=options
        )

    with monkeypatch.context() as patch:
        patch.setattr(osha_files, "datetime", Clock)
        await gateway.execute(visit("700000001"), request_id="held")
    # The older years do not come. The visit was read, and only its violations are unknown.
    publisher.failure = FAILURES["403"]
    part = await gateway.execute(visit("700000005"), request_id="held")
    assert incomplete(part) and part.data["inspection"]["violations_known"] is False
    publisher.failure = None
    whole = await gateway.execute(visit("700000005"), request_id="held")
    assert not incomplete(whole) and whole.data["inspection"]["violation_count"] == 1
    assert publisher.asked and whole.provenance.oldest_read_at
    # A search of the older years reads them too, and joins them to the rows read before.
    gateway, again = gateway_for(settings, HELD["osha_files"][1], publisher)
    with monkeypatch.context() as patch:
        patch.setattr(osha_files, "datetime", Clock)
        await gateway.execute(visit("700000001"), request_id="held")
    search = ExecuteRequest(
        provider="osha-violations",
        capability="inspections.search",
        options={"company_name": "Acme", "opened_from": "2017-01-01"},
    )
    found = await gateway.execute(search, request_id="held")
    assert found.data["inspections"] and found.provenance.oldest_read_at == first_read
    await again.close()
    await http.close()


async def test_a_site_that_refused_is_told_with_the_time_of_the_refusal(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The site is not asked again for an hour, so the second answer is as old as the first."""
    publisher = Publisher(sites.Web({"example.com": {}}), at("example.com"))
    publisher.failure = FAILURES["403"]
    gateway, http = gateway_for(
        settings, lambda settings, http: company_sites.CompanySitesAdapter(http), publisher
    )
    call = ExecuteRequest(
        provider="company-site",
        capability="claims.read",
        options={"domain": "example.com"},
        cache_ttl_seconds=0,
    )
    first = await gateway.execute(call, request_id="held")
    publisher.asked = 0
    later = await gateway.execute(call, request_id="held")
    assert first.data["status"] == later.data["status"] == "refused" and publisher.asked == 0
    read_at = datetime.fromisoformat(str(first.data["read_at"]))
    assert later.provenance.oldest_read_at == later.provenance.fetched_at == read_at
    await http.close()


async def test_a_copy_on_disk_has_the_time_of_its_download(
    settings: Settings, tmp_path: Path
) -> None:
    kept, folder = (
        settings.model_copy(update={"lakehouse_dir": tmp_path}),
        tmp_path / "cache" / "all-the-places",
    )
    call = ExecuteRequest(provider="hotel-operators", capability="operators.search", options={})
    written = (datetime.now(UTC) - timedelta(days=2)).replace(microsecond=0)
    for turn in range(2):  # The second one is a new process with the same folder.
        gateway, http = gateway_for(kept, first_of(hotel_operators), chains.Publisher())
        answer = await gateway.execute(call, request_id="held")
        await http.close()
        copies = list(folder.glob("*.z"))
        assert copies and (turn == 0 or answer.provenance.oldest_read_at)
        for path in copies:
            os.utime(path, (written.timestamp(), written.timestamp()))
    assert answer.provenance.oldest_read_at == written


async def asked_with_a_refusal(
    settings: Settings,
    build: Any,
    publisher: Handler,
    part: Callable[[httpx.Request], bool],
    call: tuple[str, str, dict[str, Any]],
) -> ExecuteResponse:
    """One answer while the publisher refuses this part."""
    refusing = Publisher(publisher, part)
    refusing.failure = FAILURES["403"]
    gateway, http = gateway_for(settings, build, refusing)
    provider, capability, options = call
    request = ExecuteRequest(provider=provider, capability=capability, options=options)
    try:
        return await gateway.execute(request, request_id="refused")
    finally:
        assert refusing.refused, "The part was never asked for"
        await http.close()


async def test_a_place_is_not_called_empty_while_a_list_is_missing(settings: Settings) -> None:
    """The hotels of this state can be in the list that did not come."""
    call = ("hotel-operators", "operators.search", {"state": "WY"})
    build = first_of(hotel_operators)
    answer = await asked_with_a_refusal(
        settings, build, chains.Publisher(), at("output/sonesta"), call
    )
    notes = " ".join(answer.data["notes"])
    assert "Sonesta" in notes and "list no hotel in WY" not in notes
    assert "The three chains list" not in notes and "Marriott and IHG list" in notes


async def test_a_filter_that_needs_a_failed_table_is_no_empty_answer(settings: Settings) -> None:
    call = ("epa-facilities", "water_systems.search", {"state": "OH", "county": "Clark"})
    with pytest.raises(UpstreamError):
        await asked_with_a_refusal(settings, first_of(epa), epa.Epa(), at("geographic_area"), call)


async def test_a_company_is_not_unknown_while_its_counts_are_missing(settings: Settings) -> None:
    counts = at("group_by=familleavis")
    call = ("france-bodacc", "companies.get", {"siren": "100000009"})
    answer = await asked_with_a_refusal(settings, first_of(france), gazette(), counts, call)
    assert answer.data["notices"] and "has no notice for" not in answer.data["note"]
    none = ("france-bodacc", "companies.get", {"siren": "100000009", "events": "accounts"})
    with pytest.raises(UpstreamError):
        await asked_with_a_refusal(settings, first_of(france), france.Portal(), counts, none)


async def test_a_branch_keeps_its_head_office_when_both_parents_fail(settings: Settings) -> None:
    links = notices.HEAD_LINK | {
        f"{role}-parent": {"links": gleif.REL_LINKS} for role in ("direct", "ultimate")
    }
    branch = notices._entity(notices.BRANCH, "BRANCH", "ISSUED", links)

    def register(request: httpx.Request) -> httpx.Response:
        if request.url.path == f"{notices.RECORDS}/{notices.BRANCH}":
            return httpx.Response(200, json={"data": branch})
        return notices._gleif()(request)

    answer = await asked_with_a_refusal(
        settings,
        lambda settings, http: registries.GLEIFAdapter(http),
        register,
        at("-parent-relationship"),
        ("gleif", "lei-records.parents", {"lei": notices.BRANCH}),
    )
    assert answer.partial and answer.data["head_office"]["head_office"]["lei"] == notices.HEAD
    assert answer.data["direct_parent"]["status"] == "lookup_failed"


async def test_no_board_is_an_incomplete_answer_while_the_careers_page_refuses(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    answer = await asked_with_a_refusal(
        settings,
        first_of(ads),
        boards._site(boards.CAREERS),
        at(f"{boards.HOME}/careers"),
        ("job-ad-tools", "boards.find", {"company": boards.HOME}),
    )
    assert answer.data["boards"] == [] and incomplete(answer)
    # The ads of the company are then not missing either. They could not be looked for.
    publisher = Publisher(boards._site(boards.CAREERS), at(f"{boards.HOME}/careers"))
    publisher.failure = FAILURES["403"]
    gateway, http = gateway_for(settings, first_of(ads), publisher)
    call = ExecuteRequest(
        provider="job-ad-tools", capability=ads.MENTIONED, options={"company": boards.HOME}
    )
    with pytest.raises(UpstreamError) as error:
        await gateway.execute(call, request_id="ads")
    assert not isinstance(error.value, ResourceNotFound)
    await http.close()


async def test_an_ad_that_was_too_slow_leaves_an_incomplete_answer(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ads.job_tools, "_SECONDS", 0.0)

    async def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/1"):
            await asyncio.sleep(1.5)
        return ads._smart(3)(request)

    gateway, http = gateway_for(settings, first_of(ads), slow)
    call = ExecuteRequest(provider="job-ad-tools", capability=ads.MENTIONED, options=ads.SMART)
    answer = await gateway.execute(call, request_id="slow")
    await http.close()
    assert answer.data["ads_read"] == 2 and incomplete(answer)


async def test_host_names_that_did_not_come_are_null_and_not_an_empty_list(
    settings: Settings,
) -> None:
    answer = await asked_with_a_refusal(
        settings,
        lambda settings, http: ip_company.IpCompanyAdapter(http),
        b2b._mock_transport,
        at("reverse-dns-ip"),
        ("ip-company", "ip.lookup", {"ip": "17.253.144.10"}),
    )
    assert answer.data["organization"] and answer.data["rdns_hosts"] is None


async def test_payments_that_did_not_come_are_said_to_be_missing(settings: Settings) -> None:
    options = {"query": "buckeye", "include_payments": True}
    answer = await asked_with_a_refusal(
        settings,
        first_of(cms_quality.module),
        cms_quality.Cms(),
        at(cms_quality.module._VOLUME.uuid),
        ("cms-provider-metrics", cms_quality.PRACTICES, options),
    )
    assert incomplete(answer) and "medicare_payments" not in answer.data["practices"][0]
    assert "medicare_payments is missing here" in answer.data["note"]


async def test_a_second_page_with_rows_of_another_form_keeps_the_first(settings: Settings) -> None:
    register = lobbying.Register(lobbying._many(30))

    def publisher(request: httpx.Request) -> httpx.Response:
        if at("page=2")(request):
            return httpx.Response(200, json={"count": 30, "results": [{"other": 1}], "next": None})
        return register(request)

    gateway, http = gateway_for(settings, first_of(lobbying), publisher)
    options = {"firm": "Birch", "year": 2026, "quarter": 3}
    call = ExecuteRequest(provider="us-lobbying", capability="firms.clients", options=options)
    answer = await gateway.execute(call, request_id="page")
    await http.close()
    assert answer.data["clients"] and incomplete(answer)


async def test_organizations_whose_state_did_not_come_are_counted(settings: Settings) -> None:
    call = ("nonprofit-filings", "filings.search", {"name": "housing", "state": "NM"})
    answer = await asked_with_a_refusal(
        settings, first_of(nonprofits), nonprofits.Bucket(), at(nonprofits.PINE_NOW), call
    )
    assert [row["ein"] for row in answer.data["filings"]] == [nonprofits.FIR]
    assert answer.data["matches_not_checked"] == 1
    assert "This list is not complete. 1 more" in answer.data["note"]


async def test_x5_years_that_need_a_key_are_not_called_empty(settings: Settings) -> None:
    """Without the key the older years were not read, so no row is no clean record."""

    async def ask(capability: str, options: dict[str, Any]) -> ExecuteResponse:
        http = HttpGateway(
            settings, transport=httpx.MockTransport(inspections()), resolve_dns=False
        )
        registry = ProviderRegistry([osha.osha.OshaViolationsAdapter(settings, http)])
        gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
        call = ExecuteRequest(provider="osha-violations", capability=capability, options=options)
        return await gateway.execute(call, request_id="x5")

    nobody = {"company_name": "Nobody Example", "state": "OH"}
    older = await ask("inspections.search", {**nobody, "opened_from": "2010-01-01"})
    assert older.data["inspections"] == [] and incomplete(older)
    assert "PERGAMON_DOL_API_KEY" in older.data["note"]
    recent = await ask("inspections.search", {**nobody, "opened_from": "2016-01-01"})
    assert recent.data["inspections"] == [] and not incomplete(recent)
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_DOL_API_KEY"):
        await ask("inspections.get", {"activity_nr": "900000009"})
