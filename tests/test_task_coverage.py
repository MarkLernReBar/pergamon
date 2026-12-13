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
        gap, = json.loads(capsys.readouterr().out)
        assert gap["fit"] == "gap" and not gap["operations"]
        assert main(["coverage", "unknown-word"]) == 1
        assert json.loads(capsys.readouterr().out) == []
