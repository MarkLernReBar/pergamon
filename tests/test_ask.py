import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app


def test_question_endpoint_requires_opt_in(settings):
    settings.enable_ask = False
    with TestClient(create_app(settings)) as api:
        assert "/v1/ask" not in api.get("/openapi.json").json()["paths"]
        assert api.post("/v1/ask", json={"question": "a question"}).status_code == 404


def test_plain_question_previews_the_same_lookup_it_executes(settings):
    seen = []

    def respond(request: httpx.Request) -> httpx.Response:
        seen.append(request.url)
        return httpx.Response(
            200,
            json={
                "organization": {
                    "ein": 530196605,
                    "name": "American National Red Cross",
                    "state": "DC",
                }
            },
        )

    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        task = "Which charity holds EIN 53-0196605?"
        body = {"question": task}
        preview = api.post("/v1/ask", json={**body, "preview": True}).json()
        assert preview["status"] == "preview" and not seen
        assert preview["calls"][0]["options"] == {"ein": "530196605"}
        assert api.post("/v1/plan", json={"task": task}).json()["calls"] == preview["calls"]
        report = api.post("/v1/ask", json=body).json()
        assert report["status"] == "complete"
        assert len(seen) == 1 and seen[0].path.endswith("530196605.json")
        title = report["rows"][0]["fields"]["title"]
        assert title["value"] == "American National Red Cross"
        source = report["sources"][title["source"]]
        assert source["records"][0]["id"] == title["record_id"]
        assert source["provenance"]["source_urls"][0] == str(seen[0])
        assert api.post("/v1/ask", json={**body, "provider": "other"}).status_code == 422
