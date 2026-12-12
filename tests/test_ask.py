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


def test_bounded_recovery_keeps_failed_source_and_uses_actual_substitute(settings, monkeypatch):
    from pergamon.intents import Route, call

    def interpret(_: str):
        return Route(
            calls=[call("datacite", "dois.get", doi="10.1038/nature12373")],
            alternatives=[call("crossref", "works.get", doi="10.1038/nature12373")],
        )

    def respond(request: httpx.Request):
        if request.url.host == "api.datacite.org":
            return httpx.Response(404)
        return httpx.Response(
            200,
            json={
                "message": {
                    "DOI": "10.1038/nature12373",
                    "title": ["Nanometre-scale thermometry in a living cell"],
                }
            },
        )

    monkeypatch.setattr("pergamon.intent.interpret", interpret)
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        body = {"question": "Look up the title for DOI 10.1038/nature12373."}
        limited = api.post("/v1/ask", json={**body, "max_calls": 1}).json()
        assert limited["status"] == "failed" and len(limited["sources"]) == 1
        result = api.post("/v1/ask", json=body).json()
        assert result["status"] == "complete"
        assert result["sources"][0]["error"]["code"] == "not_found"
        assert result["rows"][0]["fields"]["title"]["source"] == 1
        assert result["coverage"]["limitations"]


def test_pagination_is_bounded_and_keeps_citations(settings, monkeypatch):
    from pergamon.intents import Route, call

    def interpret(_: str):
        return Route(
            calls=[
                call("socrata", "records.query", site="chicago", dataset_id="r5kz-chrr", limit=2)
            ]
        )

    offsets = []

    def respond(request: httpx.Request):
        start = int(request.url.params["$offset"])
        offsets.append(start)
        return httpx.Response(
            200, json=[{"id": str(i), "name": f"Test {i}"} for i in range(start, start + 2)]
        )

    monkeypatch.setattr("pergamon.intent.interpret", interpret)
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as api:
        body = {"question": "Show some open data records", "limit": 5}
        partial = api.post("/v1/ask", json={**body, "max_calls": 1}).json()
        assert partial["status"] == "partial" and len(partial["rows"]) == 2
        result = api.post("/v1/ask", json=body).json()
        assert result["status"] == "complete"
        assert len(result["rows"]) == 5 and offsets == [0, 2, 4]
        assert [r["fields"]["id"]["source"] for r in result["rows"]] == [0, 0, 1, 1, 2]
