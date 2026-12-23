"""Publisher URLs are local hints. Only a known record shape authorizes a record plan."""

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app


@pytest.fixture(scope="module")
def api():
    def reject(request):
        pytest.fail("Planning contacted a publisher")

    with TestClient(create_app(http_transport=httpx.MockTransport(reject), resolve_dns=False)) as c:
        yield c


@pytest.mark.parametrize(
    "url,provider,capability,options",
    [
        ("https://pypi.org/project/httpx/", "pypi", "packages.get", {"project": "httpx"}),
        ("https://crates.io/crates/serde", "crates", "crates.get", {"crate": "serde"}),
        ("https://www.npmjs.com/package/react", "npmjs", "packages.get", {"package": "react"}),
        ("https://jobs.lever.co/acme/", "lever", "postings.list", {"site": "acme"}),
        ("https://jobs.ashbyhq.com/Acme", "ashby", "board.get", {"board_name": "Acme"}),
        ("https://apply.workable.com/acme/", "workable", "jobs.list", {"account": "acme"}),
        (
            "https://www.usaspending.gov/award/CONT_AWD_TEST_1000_-NONE-_-NONE-",
            "usaspending",
            "awards.get",
            {"award_id": "CONT_AWD_TEST_1000_-NONE-_-NONE-"},
        ),
        (
            "https://data.cityofnewyork.us/resource/8wbx-tsch.json",
            "portal-data-cityofnewyork-us",
            "records.query",
            {"dataset_id": "8wbx-tsch"},
        ),
    ],
)
def test_exact_link_to_record(api, url, provider, capability, options):
    result = api.post("/v1/plan", json={"task": url}).json()
    assert result["route"] == "identifier"
    [call] = result["calls"]
    assert (call["provider"], call["capability"], call["options"]) == (
        provider,
        capability,
        options,
    )
    assert not api.post("/v1/plan", json={"task": url, "inputs": {"limit": 5}}).json()["calls"]


def test_publisher_host(api):
    registry = api.app.state.registry
    for text in ["data.cityofnewyork.us", "https://DATA.cityofnewyork.us/"]:
        result = registry.search_capabilities(text)
        assert [r.capability for r in result] == [
            "datasets.search",
            "datasets.describe",
            "records.query",
        ]
        assert {r.provider for r in result} == {"portal-data-cityofnewyork-us"}
        assert [r.id for r in registry.search(text)] == ["portal-data-cityofnewyork-us"]
    assert registry.search_capabilities("https://pypi.org.evil.example/") == []


@pytest.mark.parametrize(
    "bad",
    [
        "https://pypi.org/project/../",
        "https://jobs.lever.co/account?key=sensitive",
        "https://pypi.org/project/httpx/0.28.0/",
        "https://other.invalid/resource/8wbx-tsch.json",
        "https://data.cityofnewyork.us/resource/8wbx-tsch.json?$limit=1",
    ],
)
def test_never_broaden_a_link(api, bad):
    assert api.post("/v1/plan", json={"task": bad}).json()["route"] == "unmatched"


@pytest.mark.parametrize(
    "url,provider",
    [
        ("https://www.sec.gov/edgar/browse/?CIK=320193", "sec"),
        ("https://data.sec.gov/submissions/CIK0000320193.json", "sec"),
        ("https://pypi.org/project/requests/#files", "pypi"),
    ],
)
def test_link_decoration_is_ignored_only_for_discovery(api, url, provider):
    result = api.get("/v1/capabilities/search", params={"q": url}).raise_for_status().json()
    assert {row["provider"] for row in result} == {provider}
    plan = api.post("/v1/plan", json={"task": url}).raise_for_status().json()
    assert plan["route"] == "unmatched" and not plan["calls"]
