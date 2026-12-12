"""Verify a descriptive museum lookup against two publisher records."""

from __future__ import annotations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intents.holdings import HoldingsRoute, interpret

QUESTION = (
    "In the Chicago collection, who painted a scene of Venice with gondolas and bridges? "
    "What is the museum object identifier?"
)


def test_an_identifier_request_is_not_a_supplied_artwork_title():
    q = (
        "A painting of an autumn garden with roses and birds hangs in a Chicago museum. "
        "What artwork ID does the museum give it?"
    )
    route = interpret(q)
    assert isinstance(route, HoldingsRoute) and route.artwork_type == "Painting"
    assert not route.title and "garden" in route.terms


@pytest.mark.parametrize("issue", ["id", "credit", "title", "medium", "tie", "tag", None])
def test_corroborate_only_a_unique_publisher_match(settings, issue):
    settings.enable_ask = True
    obj = {
        "id": 79,
        "title": "View of Venice",
        "artist_title": "Painter One",
        "artwork_type_title": "Painting",
        "subject_titles": [
            "trees",
            "clouds",
            "light",
            "houses",
            "shadows",
            "Venice",
            "gondolas",
            "bridges",
        ],
    }
    wrong_type = {
        **obj,
        "id": 24,
        "artwork_type_title": "Photograph",
        "title": "Gondolas and bridges in Venice",
    }
    seen = []

    def handle(request):
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(404)
        assert request.url.host == "api.artic.edu"
        assert "subject_titles" in request.url.params["fields"]
        seen.append(request.url.path)
        if request.url.path.endswith("/search"):
            other = {**obj, "id": 425} if issue == "tie" else wrong_type
            return httpx.Response(200, json={"data": [other, obj]})
        assert request.url.path == "/api/v1/artworks/79"
        changes = {
            "id": {"id": 1},
            "credit": {"artist_title": "Another artist"},
            "title": {"title": "Different title"},
            "medium": {"artwork_type_title": "Photograph"},
            "tag": {"subject_titles": ["Venice", "gondolas"]},
        }
        return httpx.Response(200, json={"data": {**obj, **changes.get(issue, {})}})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handle), resolve_dns=False)
    ) as client:
        report = client.post("/v1/ask", json={"question": QUESTION}).raise_for_status().json()
    assert len(seen) == (1 if issue == "tie" else 2)
    if issue:
        assert report["status"] != "complete" and report["rows"] == []
    else:
        assert report["status"] == "complete"
        (row,) = report["rows"]
        assert row["key"] == "artic:79"
        assert row["fields"]["authors"]["source"] == 1
        assert row["fields"]["labels"]["value"][-3:] == ["Venice", "gondolas", "bridges"]
        assert row["fields"]["artwork_type"]["value"] == "Painting"
        assert len(report["sources"]) == 2
