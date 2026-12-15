from pathlib import Path

from fastapi.testclient import TestClient

from pergamon.app import create_app


def test_workbench_is_delivered_by_the_local_opt_in_server(settings):
    settings.enable_ask = False
    with TestClient(create_app(settings)) as api:
        assert api.get("/ask/").status_code == 404
        assert api.post("/v1/ask/export", json={}).status_code == 404
    settings.enable_ask = True
    with TestClient(create_app(settings)) as api:
        page = api.get("/ask").raise_for_status()
        assert str(page.url).endswith("/ask/")
        assert 'id="ask-form"' in page.text and "connect-src 'self'" in page.text
        for name in ("workbench.css", "workbench.js"):
            assert name in page.text
            assert api.get("/ask/" + name).raise_for_status().content
        for name in (
            "mark.svg",
            "inter.woff2",
            "newsreader.woff2",
            "inter-LICENSE.txt",
            "newsreader-LICENSE.txt",
        ):
            assert api.get("/ask/" + name).content == (Path("docs/assets") / name).read_bytes()


def test_watchlist_page_is_linked_and_delivered(settings):
    settings.enable_ask = True
    with TestClient(create_app(settings)) as api:
        index = api.get("/ask/").raise_for_status()
        # The watchlist is reachable prominently: header navigation and a callout card.
        assert 'href="watch.html">Company watchlist</a>' in index.text
        assert 'class="watch-card" href="watch.html"' in index.text

        page = api.get("/ask/watch.html").raise_for_status()
        assert "connect-src 'self'" in page.text
        assert 'id="watch-form"' in page.text
        for name in ("watch.css", "watch.js", "workbench.css"):
            assert api.get("/ask/" + name).raise_for_status().content

        script = api.get("/ask/watch.js").raise_for_status().text
        assert "/v1/workflows/run" in script
        # A starter list ships in the page script, and every column the page accepts.
        assert "company,provider,board,lei" in script
        assert "greenhouse" in script and "6354003LMZZAKOPXLX69" in script


def test_watchlist_calls_preview_offline_against_the_real_app(settings):
    """The review path the watchlist page uses must contact no publisher."""
    settings.enable_ask = True
    with TestClient(create_app(settings)) as api:
        by_name = {
            "workflow": "company",
            "limit": 5,
            "fresh": True,
            "inputs": {"legal_name": "Ford Foundation"},
        }
        by_lei = {
            "workflow": "company",
            "limit": 5,
            "fresh": True,
            "inputs": {"lei": "6354003LMZZAKOPXLX69"},
        }
        hiring = {
            "workflow": "hiring",
            "limit": 5,
            "fresh": True,
            "inputs": {"provider": "greenhouse", "board": "stripe"},
        }
        for payload in (by_name, by_lei, hiring):
            response = api.post("/v1/workflows/run", json={**payload, "preview": True})
            assert response.status_code == 200, response.text
            report = response.json()
            assert report["status"] == "preview"
            assert report["sources"] == []
            assert report["calls"], "A preview must still list the planned calls"


def test_watchlist_row_failures_keep_the_server_contract(settings):
    """Per-row failures the page surfaces come from real validation errors."""
    settings.enable_ask = True
    with TestClient(create_app(settings)) as api:
        bad_board = {
            "workflow": "hiring",
            "limit": 5,
            "fresh": True,
            "inputs": {"provider": "greenhouse", "board": "bad board!"},
        }
        assert api.post("/v1/workflows/run", json=bad_board).status_code == 422
        bad_lei = {
            "workflow": "company",
            "limit": 5,
            "fresh": True,
            "inputs": {"lei": "TOOSHORT"},
        }
        assert api.post("/v1/workflows/run", json=bad_lei).status_code == 422
