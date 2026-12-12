import httpx
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.packages import _words, interpret


def test_description_compares_inflections():
    assert _words("caching logs") == _words("caching logging")
    assert _words("dog") != _words("do")
    assert _words("arrays and libraries") == _words("array and library")


def test_named_packages_are_left_to_exact_lookup():
    assert not interpret("What metadata does the npm package 'express' publish?")
    assert not interpret("Get the PyPI project named Rich.")
    assert not interpret("My package is still missing, can you help?")


def test_registry_results_require_evidence_for_the_topic(settings):
    settings.enable_ask = True
    clients = []
    downloads = 53

    def handler(request: httpx.Request):
        clients.append(request.url.host)
        assert request.url.host == "packagist.org"
        assert request.url.params["q"] == "testing"
        return httpx.Response(
            200,
            json={
                "total": 4,
                "results": [
                    {
                        "name": "p/interfaces",
                        "description": "Interface for testing",
                        "downloads": 500,
                    },
                    {
                        "name": "p/translation",
                        "description": "Translates catalogs",
                        "downloads": 700,
                    },
                    {
                        "name": "p/one",
                        "description": "Run tests in parallel",
                        "downloads": downloads,
                    },
                    {"name": "p/two", "description": "Testing framework", "downloads": 10},
                ],
            },
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    ) as api:
        body = {
            "question": (
                "For application testing, PHP projects typically install one package. "
                "What description does its record give?"
            ),
            "fresh": True,
        }
        assert api.post("/v1/ask", json={**body, "preview": True}).json()["status"] == "preview"
        assert clients == []
        result = api.post("/v1/ask", json=body).raise_for_status().json()
        assert result["rows"][0]["key"] == "p/one"
        assert result["rows"][0]["fields"]["downloads"]["value"] == 53
        downloads = 10
        tied = api.post("/v1/ask", json=body).raise_for_status().json()
        assert tied["status"] != "complete" and not tied["rows"]


def test_crate_download_sort_is_optional_and_bounded(settings):
    settings.enable_ask = True
    seen = []

    def handler(request: httpx.Request):
        seen.append(request.url.params.get("sort"))
        return httpx.Response(200, json={"crates": [], "meta": {"total": 0}})

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(handler), resolve_dns=False)
    ) as api:
        for sort in [None, "downloads", "garbage"]:
            response = (
                api.post(
                    "/v1/records",
                    json={
                        "calls": [
                            {
                                "provider": "crates",
                                "capability": "crates.search",
                                "options": {
                                    "query": "graphics",
                                    **({"sort": sort} if sort else {}),
                                },
                            }
                        ]
                    },
                )
                .raise_for_status()
                .json()
            )
            if sort == "garbage":
                assert response["sources"][0]["error"]["code"] == "invalid_options"
        assert seen == [None, "downloads"]
