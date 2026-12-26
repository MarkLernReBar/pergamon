"""Plain questions reach a source that fits, or an answer that says no source has the fact."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.agent import search_tasks
from pergamon.app import create_app
from pergamon.cache import MemoryCache
from pergamon.cli import main
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest
from pergamon.errors import NetworkRefused
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.planning import PlanRequest, build_plan
from pergamon.providers.factory import build_adapters
from pergamon.registry import ProviderRegistry
from pergamon.sales_facts import fact_map, fact_routes, matching_gaps, other_routes

SALES = Path(__file__).resolve().parents[1] / "scripts/acceptance/sales"


@pytest.fixture(scope="module")
def registry() -> ProviderRegistry:
    # No contact email and no keys, as on a fresh install.
    settings = Settings(_env_file=None)
    return ProviderRegistry(build_adapters(settings, HttpGateway(settings)))


def _top(registry: ProviderRegistry, question: str, limit: int = 3) -> list[str]:
    return [f"{p}:{c}" for p, c in registry.rank_capabilities(question, limit=limit)]


def test_every_example_reaches_its_own_fact(registry) -> None:
    for fact in fact_map().facts:
        assert fact.matches(fact.ask), fact.id
        assert set(_top(registry, fact.ask)) & set(fact.routes), fact.id
    for gap in fact_map().not_covered:
        assert gap.label in [found.fact for found in registry.not_covered(gap.ask)], gap.id
        for route in gap.instead:
            registry.capability(*route.split(":"))
        assert bool(gap.instead) == bool(gap.help), gap.id


def test_phrasings_written_after_the_map(registry) -> None:
    rows = json.loads((SALES / "unseen.json").read_text(encoding="utf-8"))
    assert len(rows) == 60
    missed = []
    for row in rows:
        gaps = [gap.id for gap in matching_gaps(row["question"])]
        if "not_covered" in row:
            fits = row["not_covered"] in gaps
        else:
            fits = not gaps and bool(set(_top(registry, row["question"])) & set(row["routes"]))
        if not fits:
            missed.append(row["question"])
    assert missed == []


@pytest.mark.parametrize(
    ("question", "first"),
    [
        # One named company goes to a source for one company, and not to a list.
        ("Does this plumbing company also clean drains", "company-site:claims.read"),
        ("What services does this moving company offer", "company-site:claims.read"),
        ("How many service bays does this truck repair shop have", "company-site:claims.read"),
        ("What software does this flight school use for booking", "company-site:site.software"),
        ("What tenant portal does this property manager use", "company-site:site.software"),
        # A list goes to a source of lists.
        ("Foundation repair contractors in Oklahoma", "industry-directories:listings.search"),
        ("Machine shops in Ohio under NAICS 332710", "industry-directories:listings.search"),
        ("Moving companies whose authority is inactive in Texas", "fmcsa-fleets:carriers.search"),
        (
            "Orthopedic practices in Ohio with 4 or more locations",
            "cms-provider-metrics:practices.search",
        ),
        # The source that needs no setting comes first.
        ("Does this company offer a 401(k)", "employer-registers:headcounts.search"),
        ("Which security log product does this company use", "job-ad-tools:tools.mentioned"),
        ("What endpoint security do they run", "job-ad-tools:tools.mentioned"),
        ("What accounting software does this hotel group use", "job-ad-tools:tools.mentioned"),
    ],
)
def test_the_first_result_fits(registry, question: str, first: str) -> None:
    assert _top(registry, question)[0] == first


@pytest.mark.parametrize(
    ("question", "gap"),
    [
        ("Which Ohio companies have UCC liens", "liens"),
        ("List of property managers that use Buildium", "software_customers"),
        ("Annual revenue of a private cabinet shop", "private_revenue"),
        ("How many pools does this pool service clean", "customers_served"),
        ("Diesel repair shops hiring technicians in Dallas", "jobs_by_trade"),
        ("What is the Google rating of this store", "online_ratings"),
        ("Which core banking platform does this credit union run", "core_banking"),
    ],
)
def test_a_fact_nobody_publishes_is_said_first(registry, question: str, gap: str) -> None:
    (found, *_) = search_tasks(registry, question, 3, capabilities_only=True)
    label = next(g.label for g in fact_map().not_covered if g.id == gap)
    assert found["kind"] == "not_covered" and found["fact"] == label
    assert found["source"] and "provider" not in found
    # Only tools that give something near it follow.
    near = next(g.instead for g in fact_map().not_covered if g.id == gap)
    assert set(_top(registry, question, 20)) == set(near)


def test_connecticut_liens_are_no_gap(registry) -> None:
    question = "UCC liens on machine shops in Connecticut"
    assert not matching_gaps(question)
    assert _top(registry, question)[0] == "connecticut-registry:liens.search"


def test_a_source_without_its_setting_goes_behind_the_others() -> None:
    question = "Which companies are replacing their ERP system"
    every = fact_routes(question)
    assert len(every) > 0
    ready = fact_routes(
        "Georgia employers with a 401(k)", lambda r: r != "dol-form5500:plans.search"
    )
    assert ready == ["employer-registers:headcounts.search", "dol-form5500:plans.search"]


def test_http_and_the_command_line_say_the_same(settings, capsys) -> None:
    question = "Revenue of a privately held bakery"
    with TestClient(create_app(settings)) as client:
        rows = client.get("/v1/capabilities/search", params={"q": question}).json()
        assert rows[0]["kind"] == "not_covered" and rows[1]["provider"]
        whole = client.get("/v1/search", params={"q": question, "limit": 3}).json()
        assert whole["not_covered"] == rows[:1]
    assert main(["facts", question]) == 0
    listing = json.loads(capsys.readouterr().out)
    assert [gap["id"] for gap in listing["not_covered_here"]] == ["private_revenue"]


def test_a_plan_says_that_no_source_holds_the_fact(registry) -> None:
    plan = build_plan(
        registry, PlanRequest(task="Revenue of a privately held bakery"), enable_ask=False
    )
    assert plan.route == "unmatched" and not plan.calls and not plan.candidates
    assert "No source here holds this fact" in plan.guidance
    assert "employer-registers:headcounts.search" in plan.guidance


@pytest.mark.parametrize(
    ("question", "first"),
    [
        ("Find bills in the Oregon legislature about water rights", "openstates:bills.search"),
        ("Find recent community blog articles about TypeScript.", "devto:articles.search"),
        ("spaceflight news about Starship", "spaceflightnews:articles.search"),
    ],
)
def test_a_narrow_source_needs_its_own_words(registry, question: str, first: str) -> None:
    assert _top(registry, question)[0] == first


async def test_a_refused_host_names_other_sources_of_the_fact(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ProxyError("403 Forbidden", request=request)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    registry = ProviderRegistry(build_adapters(settings, http))
    gateway = Gateway(settings=settings, registry=registry, http=http, cache=MemoryCache())
    request = ExecuteRequest(
        provider="fmcsa-safer", capability="carriers.get", options={"query": "80321"}
    )
    with pytest.raises(NetworkRefused, match=r"safer\.fmcsa\.dot\.gov") as caught:
        await gateway.execute(request, request_id="one")
    others = caught.value.details["other_sources"]
    assert "fmcsa-fleets:carriers.search" in others and others == other_routes(
        "fmcsa-safer:carriers.get"
    )
    await http.close()
