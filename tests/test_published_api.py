"""The two published schemas must match their servers, including no-table replies."""

import json
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app

DOCS = Path(__file__).resolve().parents[1] / "docs"


@pytest.mark.parametrize("enabled", [False, True])
def test_published_schema_matches_each_mode_and_real_preview(settings, enabled):
    settings.enable_ask = enabled
    artifact = DOCS / ("ask-openapi.json" if enabled else "openapi.json")
    with TestClient(create_app(settings)) as api:
        spec = api.get("/openapi.json").raise_for_status().json()
        assert json.loads(artifact.read_bytes()) == spec
        assert ("/v1/ask" in spec["paths"]) == enabled
        if not enabled:
            assert api.get("/ask/").status_code == 404
            return
        table = spec["paths"]["/v1/ask.csv"]["post"]["responses"]["200"]["content"]
        full = spec["paths"]["/v1/ask"]["post"]["responses"]["200"]["content"]
        assert table["application/json"] == full["application/json"]
        assert table["text/csv"]["schema"]["type"] == "string"
        query = {"question": "Which charity holds EIN 13-1684331?", "preview": True}
        reply = api.post("/v1/ask.csv", json=query).raise_for_status()
        assert reply.headers["content-type"] == "application/json"
        assert reply.json() == api.post("/v1/ask", json=query).json()
        assert reply.json()["status"] == "preview" and not reply.json()["sources"]
