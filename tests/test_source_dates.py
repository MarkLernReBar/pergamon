"""Report a publication year as a year and leave the original primitive contract intact."""

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.mappers_scholarly import _crossref_publication
from pergamon.research import RecordCall, _compact


@pytest.mark.parametrize("date", ["1906", "c. 1868–73", "1898–1902"])
def test_named_museum_item_carries_the_publisher_date_and_material(settings, date):
    settings.enable_ask = True

    def museum(request):
        assert request.url.path == "/api/v1/artworks/16568"
        return httpx.Response(
            200,
            json={
                "data": {
                    "id": 16568,
                    "title": "Water Lilies",
                    "date_display": date,
                    "artist_display": "Claude Monet",
                    "medium_display": "Oil on canvas",
                    "department_title": "Painting and Sculpture of Europe",
                    "place_of_origin": "France",
                    "classification_title": "painting",
                }
            },
        )

    app = create_app(settings, http_transport=httpx.MockTransport(museum), resolve_dns=False)
    with TestClient(app) as client:
        request = {
            "question": (
                "I need the title, artist and date of object 16568 at the Art Institute of Chicago."
            )
        }
        report = client.post("/v1/ask", json=request).raise_for_status().json()
        fields = report["rows"][0]["fields"]
        assert fields["date_display"]["value"] == date
        assert fields["medium"]["value"] == "Oil on canvas"
        assert fields["place_of_origin"]["value"] == "France"
        assert fields["classification"]["value"] == "painting"
        assert fields["department"]["value"] == "Painting and Sculpture of Europe"
        csv = client.post("/v1/ask/export", json=report).raise_for_status().text
        assert date in csv and "1906-01-01" not in csv
        if date == "1906":
            assert fields["published_at"]["value"] == "1906"
            assert fields["date_precision"]["value"] == "year"
            call = report["calls"][0]
            payload = {k: call[k] for k in ("provider", "capability", "options")}
            source = client.post("/v1/scrape", json=payload).raise_for_status().json()
            assert source["primitives"][0]["published_at"].startswith("1906-01-01")
        else:
            assert "published_at" not in fields


@pytest.mark.parametrize(
    ("parts", "expected"),
    [
        ([2001], "2001"),
        ([2001, 5], "2001-05"),
        ([2001, 5, 1], "2001-05-01T00:00:00Z"),
    ],
)
def test_citation_distinguishes_partial_dates_from_an_actual_first_day(parts, expected):
    paper = _crossref_publication(
        "crossref", {"title": ["Catalogue"], "published": {"date-parts": [parts]}}
    )
    call = RecordCall(provider="crossref", capability="works.get", options={"doi": "10.5555/ab"})
    assert _compact(call, paper, ("date_display",)).facts["published_at"] == expected
    assert _compact(call, paper).facts["published_at"].endswith("T00:00:00Z")
