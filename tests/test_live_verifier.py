"""Exercise rate limiting over a real HTTP connection with a local test server."""

from __future__ import annotations

import asyncio
import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import httpx
import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


def test_season_checks_count_places_and_match_each_period(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from verify_parity import check_record_counts

    from pergamon.contracts import ExecuteResponse

    periods = [
        {"start": "2026-05-01", "stop": "2026-09-30"},
        {"start": "2026-12-05", "stop": "2027-03-29"},
    ]
    result = ExecuteResponse.model_validate({
        "provider": "odh-stays",
        "capability": "operating_seasons.search",
        "data": {"count": 1, "seasons": [{"id": "lift", "schedules": periods}]},
        "primitives": [
            {
                "kind": "event", "provider": "odh-stays", "title": "Lift", "name": "Lift",
                "id": f"odh-stays:season:lift:{period['start']}:{period['stop']}",
            }
            for period in periods
        ],
        "provenance": {
            "source_urls": ["https://tourism.api.opendatahub.com/v1/ODHActivityPoi"],
            "fetched_at": "2026-12-13T00:00:00Z", "upstream_status": 200,
        },
    })
    check_record_counts(result)
    with pytest.raises(AssertionError):
        check_record_counts(result.model_copy(update={"primitives": result.primitives[:1]}))
    result.primitives[1].id = "odh-stays:season:other:2026-12-05:2027-03-29"
    with pytest.raises(AssertionError):
        check_record_counts(result)


async def test_verifier_keeps_earlier_results_and_stops_retries(tmp_path: Path, monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from live_verify import LiveContext, RateLimited, save_case

    requests: list[str] = []

    class Limit(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            self.rfile.read(int(self.headers["Content-Length"]))
            requests.append(self.path)
            self.send_response(429)
            self.send_header("Retry-After", "2700")
            self.send_header("Content-Length", "0")
            self.end_headers()

    log = tmp_path / "cases.jsonl"
    save_case(log, {"status": "passed", "provider": "completed"})
    with HTTPServer(("127.0.0.1", 0), Limit) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            async with httpx.AsyncClient(base_url=f"http://127.0.0.1:{server.server_port}") as api:
                ctx = LiveContext(api)
                for capability in ("parks.search", "alerts.list"):
                    async with asyncio.timeout(5):
                        with pytest.raises(RateLimited) as error:
                            await ctx.call("nps", capability, {})
                    save_case(log, {"status": "failed", "error": str(error.value)})
        finally:
            await asyncio.to_thread(server.shutdown)
            worker.join()
    assert requests == ["/v1/scrape"]
    passed, failed, skipped = [json.loads(line) for line in log.read_text().splitlines()]
    assert passed["status"] == "passed"
    assert "429" in failed["error"] and "2700" in failed["error"]
    assert "Skipped" in skipped["error"]


def test_provider_options_round_trip_exactly_as_json(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS))
    from live_verify import cases

    for case in cases():
        assert json.loads(json.dumps(case.options)) == case.options, case
