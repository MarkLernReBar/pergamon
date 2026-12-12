import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intents.entertainment import research_route


def test_song_search_limits_candidates_to_recording_years():
    route = research_route("Who is the 1980s band behind 'Example Song' in the music encyclopedia?")
    assert route and route.calls[0].options["query"] == "Example Song"
    assert route.decade == 1980


def test_name_without_shared_plot_evidence_is_insufficient(settings):
    settings.enable_ask = True
    synopsis = "A doctor returns to her hometown and opens a new clinic."
    names = []

    def respond(request: httpx.Request):
        names.append(request.url.host)
        if request.url.host == "en.wikipedia.org":
            return httpx.Response(
                200,
                json={
                    "query": {
                        "pages": [
                            {
                                "title": "Sea Coast (TV series)",
                                "pageid": 120,
                                "extract": "Malik is a lighthouse keeper.",
                            }
                        ]
                    }
                },
            )
        assert request.url.host == "api.tvmaze.com"
        assert request.url.params["q"] == "Sea Coast"
        return httpx.Response(
            200,
            json=[
                {
                    "show": {
                        "id": 723,
                        "genres": ["Drama"],
                        "name": "Sea Coast",
                        "url": "https://www.tvmaze.com/shows/723",
                        "summary": synopsis,
                    }
                }
            ],
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        question = "Which series follows a lighthouse keeper named Malik? TV catalog entry?"

        def submit():
            return (
                api.post("/v1/ask", json={"question": question, "fresh": True})
                .raise_for_status()
                .json()
            )

        wrong = submit()
        assert names == ["en.wikipedia.org", "api.tvmaze.com"]
        assert not wrong["rows"] and wrong["status"] == "failed"
        synopsis = "Malik is a lighthouse keeper who lives on an island."
        good = submit()
        assert good["status"] == "complete"
        row = good["rows"][0]
        assert row["fields"]["reference_title"]["source"] == 0
        assert row["fields"]["title"]["source"] == 1
