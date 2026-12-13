import json
from pathlib import Path

from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.mcp_server import create_server


async def test_agent_can_use_coverage_without_a_lookup(settings, capsys):
    server = create_server(settings, compact=True)
    (result,) = await server.read_resource("pergamon://coverage")
    rows = json.loads(result.content)
    path = Path(__file__).parents[1] / "docs" / "assets" / "coverage.json"
    assert rows == json.loads(path.read_text())
    assert len({row["task"] for row in rows}) == len(rows) == 56
    with TestClient(create_app(settings)) as api:
        assert api.get("/v1/coverage").json() == rows
        for row in rows:
            for operation in row["operations"]:
                assert api.app.state.registry.exact_capability(operation)
        partial = api.get("/v1/coverage", params={"q": "HIRING"}).json()
        assert partial[0]["fit"] == "partial"
        assert "greenhouse:jobs.list" in partial[0]["operations"]
        assert main(["coverage", "hiring"]) == 0
        assert json.loads(capsys.readouterr().out) == partial
        assert main(["coverage", "DOI"]) == 0
        doi = json.loads(capsys.readouterr().out)
        assert doi == api.get("/v1/coverage", params={"q": "doi"}).json()
        assert [task["task"] for task in doi] == ["Scholarly literature"]
        assert main(["coverage", "overnight stays"]) == 0
        lodging, = json.loads(capsys.readouterr().out)
        assert lodging["fit"] == "partial"
        assert "odh-stays:accommodations.detail" in lodging["operations"]
        assert "availability" in lodging["verify"]
        assert main(["coverage", "keyword demand"]) == 0
        demand, = json.loads(capsys.readouterr().out)
        assert demand["fit"] == "partial"
        assert demand["operations"] == ["google-trends-rss:searches.trending"]
        assert "does not measure search volume" in demand["verify"]
        assert main(["coverage", "unknown-word"]) == 1
        assert json.loads(capsys.readouterr().out) == []


NEW_OPERATIONS = {
    "Business contacts": ("contracts-finder:notices.buyer_contacts", "UK public buyers"),
    "Keyword demand": ("google-trends-rss:searches.trending", "snapshot"),
    "Advertising activity": ("adviews:commercials.get", "not an air date"),
    "Resale transactions": ("fleet-sales:equipment-sales.search", "not an asking price"),
    "Company profiles": ("gleif:lei-records.parents", "not beneficial ownership"),
    "Legal entities": ("gleif:lei-records.parents", "not beneficial ownership"),
    "Building company lists": ("fr-recherche-entreprises:companies.market", "sole traders"),
}


def test_new_operations_are_listed_with_the_limit_of_what_they_prove():
    from pergamon.coverage import task_coverage

    rows = {row.task: row for row in task_coverage()}
    for task, (operation, caveat) in NEW_OPERATIONS.items():
        assert operation in rows[task].operations, task
        assert caveat in rows[task].verify, task
    former_gaps = ("Business contacts", "Keyword demand", "Advertising activity")
    for task in (*former_gaps, "Resale transactions"):
        assert rows[task].fit == "partial", task
    assert rows["Software advisories"].fit == "unrated"


async def test_new_operations_have_a_valid_example_a_live_case_and_a_task_card(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).parents[1] / "scripts"))
    import export_explorer
    from live_verify import cases

    new = {
        ("google-trends-rss", "searches.trending"),
        ("adviews", "commercials.search"),
        ("adviews", "commercials.get"),
        ("fr-recherche-entreprises", "companies.market"),
        ("gleif", "lei-records.parents"),
        ("contracts-finder", "notices.buyer_contacts"),
        ("fleet-sales", "equipment-sales.search"),
    }
    assert new <= {(case.provider, case.capability) for case in cases()}
    # directory() validates every example against its input model and rejects an
    # operation or source that has no example or no category.
    sources = {source.id: source for source in await export_explorer.directory()}
    for provider, capability in new:
        assert capability in {op.id for op in sources[provider].operations}, capability
    tasks = json.loads((Path(__file__).parents[1] / "docs" / "assets" / "tasks.json").read_text())
    opened = {(task["providers"][0], task.get("operation")) for task in tasks}
    assert {
        ("google-trends-rss", "searches.trending"),
        ("adviews", "commercials.search"),
        ("gleif", "lei-records.parents"),
        ("fr-recherche-entreprises", "companies.market"),
        ("contracts-finder", "notices.buyer_contacts"),
        ("fleet-sales", None),
    } <= opened
