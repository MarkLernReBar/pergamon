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
