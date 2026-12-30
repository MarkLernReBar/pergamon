"""The first search result is the tool that answers, however the question is worded."""

from __future__ import annotations

import pytest

from pergamon.config import Settings
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry

FIRST = {
    "sec-revenue-screens:companies.search": [
        "Public companies with sales between $2 billion and $9 billion",
        "Which listed companies have annual revenue above $1 billion",
        "NYSE companies with $200 million to $900 million in annual sales",
        "List publicly traded firms with revenue under $100 million in Ohio",
        "Largest public companies in Texas by annual revenue",
    ],
    "sec-form-adv:advisers.search": [
        "Private equity firms in Ohio with $1 billion under management",
        "How much money does this buyout firm manage",
    ],
    "sec:companies.revenue": [
        "What were Target's net sales last year",
        "How much revenue did Nike report in 2025",
    ],
    "electric-utilities:utilities.search": [
        "How big are the investor-owned electric utilities in New England",
        "Which investor owned utilities serve more than 1 million customers",
        "Investor-owned power companies in Ohio by revenue",
    ],
    # Form D comes second here, since it needs a contact address and none is set.
    "private-deals:announcements.search": [
        "Who are the investors in this startup",
        "Has this robotics startup raised any venture capital",
        "Who bought this family-owned bakery company",
        "Private companies that were acquired in Ohio this year",
        "Software startups acquired last month",
        "Acquisitions announced by this packaging company",
    ],
    "all-the-places:brands.search": [
        "Retail chains with more than 1,000 stores",
        "Which restaurant chains have between 50 and 200 locations",
        "Biggest pharmacy chains by number of stores",
        "Gym chains with over 40 clubs",
    ],
    "all-the-places:brands.counts": [
        "How many stores does Kohl's have",
        "How many locations does Planet Fitness have",
    ],
    "nonprofit-filings:filings.search": [
        "How much income did the Salvation Army report",
        "How much revenue does the American Red Cross have",
        "What are the assets of Feeding America",
    ],
    "nonprofit-filings:organizations.search": [
        "Nonprofits in Denver with $2 million to $20 million in revenue",
    ],
    "propublica-nonprofits:organizations.search": [
        "Show the Form 990 returns of this food bank for the last five years",
    ],
    "hotel-operators:hotels.search": [
        "What brand is this hotel and who operates it",
        "Who is the franchisee of this motel",
        "Which management company operates the Riverside Inn in Tulsa",
        "Who owns and operates this resort",
    ],
    "hotel-operators:operators.search": [
        "Hotel management companies in Ohio with 10 to 40 hotels",
    ],
    "rental-managers:managers.search": [
        "Vacation rental managers with 20 to 90 homes in Florida",
        "Who manages the registered rental properties in Minneapolis",
        "Short-term rental companies in Nashville with 20 or more listings",
    ],
    "industry-directories:listings.search": [
        "Licensed pest control companies in Alabama",
        "Swimming pool service companies in Nevada with a licence",
        "Pest control firms licensed in Georgia",
        "Licensed tree service companies in New Jersey",
        "Vacation rental managers in Maine",
    ],
    "business-licenses:pest_control_licenses.search": [
        "Which exterminators in Miami, Florida have a license that expires soon",
        "Licensed termite companies in Texas",
    ],
    "asbestos-contractors:contractors.search": [
        "Licensed asbestos contractors in Virginia",
        "Asbestos abatement companies in Seattle whose license expires this spring",
    ],
    "rental-managers:managers.properties": [
        "How many rental licenses does this landlord hold in Philadelphia",
        "Rental registrations of this landlord in Washington DC",
    ],
    "nonprofit-filings:grants.search": [
        "Which foundations gave grants to this museum",
        "Animal shelters in Oregon that received grants",
    ],
    "business-licenses:contractors.permits": [
        "Contractors with the most demolition permits in Seattle this year",
    ],
    "open-data-finder:datasets.find": [
        "Newly opened restaurants in Boston this month",
        "New liquor licenses in Chicago this month",
    ],
    "job-ad-tools:employers.search": (
        "Companies hiring network engineers with Cisco experience",
        "Which employers ask for NetSuite in their job ads",
        "Companies that mention Snowflake in job postings",
        "Bakeries in Denver hiring pastry chefs",
        "Auto body shops hiring painters in Phoenix",
        "Manufacturers in Ohio hiring CNC machinists",
    ),
    "ats-intel:board.analyze": (
        "How many open jobs does Datadog have",
        "Is Shopify hiring for legal and design roles",
    ),
    "company-site:claims.read": [
        "How many airplanes does this flight school have",
        "How many planes does this flight academy fly",
    ],
    "faa-charter-operators:operators.search": [
        "How many jets does this charter company operate",
    ],
    "yellowpages:businesses.search": [
        "What is the website of this business",
        "Find the website of this company in Tulsa",
    ],
    "state-company-registers:companies.search": [
        "Is this corporation in good standing and what year was it formed",
        "When was this company incorporated",
    ],
}


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    settings = Settings(_env_file=None)
    return ProviderRegistry(build_adapters(settings, HttpGateway(settings)))


@pytest.mark.parametrize(
    ("question", "route"),
    [(question, route) for route, asked in FIRST.items() for question in asked],
)
def test_the_first_result_is_the_right_tool(registry, question: str, route: str) -> None:
    assert registry.not_covered(question) == []
    assert ":".join(registry.rank_capabilities(question, limit=1)[0]) == route
