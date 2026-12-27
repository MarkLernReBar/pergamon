"""FDA inspections. The engine and every row here are made up."""

from __future__ import annotations

import json
import re
from contextlib import asynccontextmanager

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError
from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from pergamon import http as http_module
from pergamon.errors import UnsafeUpstreamURL, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway
from pergamon.providers import fda_inspections as fda

APP = "00000000-1111-2222-3333-444444444444"
SITE = {
    "fei": "1000001", "firm": "Acme Foods, Inc.", "other_name": "Acme Foods, Inc.",
    "street": "1 Main St", "city": "Dayton", "state": "OH", "zip": "45402",
    "country": "United States", "products": "Food/Cosmetics|Veterinary", "inspections": "3",
    "last_inspection": "2026-10-01", "last_result": "OAI", "official_action_inspections": "1",
    "inspections_with_citations": "2",
}  # fmt: skip
VISIT = {
    "inspection_id": "900001", "fei": "1000001", "firm": "Acme Foods, Inc.",
    "street": "1 Main St", "city": "Dayton", "state": "OH", "zip": "45402",
    "country": "United States", "ended": "2026-10-01", "worst": "3",
    "areas": "Foodborne Biological Hazards~OAI|Food Composition~NAI",
    "products": "Food/Cosmetics", "details": "-", "citations_posted": "Yes",
}  # fmt: skip
CITED = {
    "inspection_id": "900001", "rule": "21 CFR 117.35(a)", "short": "Plant sanitation",
    "text": "You did not keep the plant clean.", "program": "Foods", "fei": "1000001",
    "firm": "Acme Foods, Inc.", "city": "Dayton", "state": "OH", "country": "United States",
    "ended": "2026-10-01",
}  # fmt: skip


class Engine:
    """Answers like the Qlik engine: it drops a selection that matches nothing."""

    def __init__(self, rows=(), *, total=None, empty=(), **faults) -> None:
        self.rows, self.empty, self.faults = list(rows), set(empty), faults
        self.total = len(self.rows) if total is None else total
        self.selected: dict[str, str] = {}
        self.cube: dict = {}
        self.handles: dict[int, str] = {}
        self.queue: list[str] = []

    async def send(self, text: str) -> None:
        call = json.loads(text)
        method, params = call["method"], call["params"]
        if self.faults.get("closed"):
            raise ConnectionClosedError(None, None)
        self.queue.append(json.dumps({"method": "OnConnected", "params": {"x": 1}}))
        if method == self.faults.get("error"):
            self.queue.append(json.dumps({"id": call["id"], "error": {"code": -1}}))
            return
        result: dict = {}
        if method == "OpenDoc":
            result = {"qReturn": {"qHandle": 1}}
        elif method == "GetAppLayout":
            result = {"qLayout": {"qLastReloadTime": "2026-12-21T11:00:36Z"}}
        elif method == "GetField":
            result = {"qReturn": self.handle(params[0])}
        elif method == "Select":
            self.selected[self.handles[call["handle"]]] = params[0]
            result = {"qReturn": True}
        elif method == "CreateSessionObject":
            if "qHyperCubeDef" in params[0]:
                self.cube = params[0]["qHyperCubeDef"]
            result = {"qReturn": self.handle(params[0]["qInfo"]["qType"])}
        elif method == "GetLayout":
            result = {"qLayout": self.layout(self.handles[call["handle"]])}
        self.queue.append(json.dumps({"id": call["id"], "result": result}))

    def handle(self, name: str) -> dict:
        self.handles[len(self.handles) + 2] = name
        return {"qHandle": len(self.handles) + 1}

    def layout(self, kind: str) -> dict:
        if kind == "CurrentSelections":
            held = [f for f in self.selected if f not in self.empty]
            return {"qSelectionObject": {
                "qSelections": [{"qField": f, "qSelectedCount": 1} for f in held]
            }}  # fmt: skip
        width = len(self.cube["qDimensions"]) + len(self.cube["qMeasures"])
        fault = {"qErrorCode": 7000} if self.faults.get("column") else None
        return {
            "qHyperCube": {
                "qSize": {"qcx": width, "qcy": self.total},
                "qDimensionInfo": [{"qError": fault}],
                "qMeasureInfo": [{}],
                "qDataPages": [
                    {"qMatrix": [[{"qText": v} for v in row.values()] for row in self.rows]}
                ],
            }
        }

    async def recv(self) -> str:
        return self.queue.pop(0)


def reader(settings, monkeypatch, engine: Engine, *, apps: str | None = None):
    def pages(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("app.txt"):
            return httpx.Response(200, text=apps or f"dev.id=x\r\nprod.id={APP}\r\n")
        # A stored copy of this file opens no visitor session, so each call asks for a new one.
        assert request.url.params["fresh"]
        return httpx.Response(200, text="var qlik;")

    gateway = HttpGateway(settings, transport=httpx.MockTransport(pages), resolve_dns=False)

    @asynccontextmanager
    async def open_socket(url, *, allowed_hosts, timeout_seconds):
        assert url.startswith(f"wss://datadashboard.fda.gov/hdr/app/{APP}/")
        assert allowed_hosts == ("datadashboard.fda.gov",)
        yield engine

    monkeypatch.setattr(gateway, "open_socket", open_socket)
    return fda.FdaInspectionsAdapter(gateway)


async def test_sites_say_how_the_last_inspection_ended(settings, monkeypatch) -> None:
    engine = Engine([SITE], total=9)
    result = await call_adapter(
        reader(settings, monkeypatch, engine),
        "sites.search",
        {"firm": "Acme Foods", "state": "oh", "product": "food", "limit": 1},
    )
    row = result.data["sites"][0]
    assert (row["firm"], row["last_inspection"], row["last_result"]) == (
        "Acme Foods, Inc.", "2026-10-01", "official_action",
    )  # fmt: skip
    assert (row["inspections"], row["official_action_inspections"]) == (3, 1)
    assert row["products"] == ["Food/Cosmetics", "Veterinary"]
    assert result.data["data_date"] == "2026-12-21"
    assert (result.page.total, result.page.next_cursor) == (9, "1")
    assert result.primitives[0].identifiers == {"fei": "1000001"}
    assert engine.selected["Inspection State Code"] == "=[Inspection State Code]='OH'"
    assert engine.selected["Product Type"] == "=[Product Type]='Food/Cosmetics'"
    assert engine.selected["Legal Name"].count("WildMatch") == 2


async def test_a_filter_that_fits_nothing_is_an_empty_answer(settings, monkeypatch) -> None:
    """The engine would answer with all of its rows here."""
    engine = Engine([SITE], total=135_528, empty={"Legal Name"})
    result = await call_adapter(
        reader(settings, monkeypatch, engine), "sites.search", {"firm": "No Such Firm"}
    )
    assert result.data["sites"] == []
    assert result.data["total"] == 0
    assert not engine.cube


async def test_inspections_keep_the_worst_result_and_each_area(settings, monkeypatch) -> None:
    engine = Engine([VISIT])
    result = await call_adapter(
        reader(settings, monkeypatch, engine),
        "inspections.search",
        {"result": "official_action", "skip_importer_checks": True, "ended_from": "2026-01-01"},
    )
    row = result.data["inspections"][0]
    assert row["result"] == "official_action"
    assert row["areas"] == [
        {"area": "Foodborne Biological Hazards", "result": "official_action"},
        {"area": "Food Composition", "result": "no_action"},
    ]
    assert row["details"] == []
    assert row["citations_posted"] is True
    assert "FSVP" in engine.selected["Inspection ID"]
    assert "Match('OAI'" in engine.selected["Inspection ID"]
    assert "MakeDate(2026,1,1)" in engine.selected["Inspection End Date"]
    assert result.primitives[0].end_at.date().isoformat() == "2026-10-01"


async def test_citations_name_the_rule(settings, monkeypatch) -> None:
    engine = Engine([CITED])
    result = await call_adapter(
        reader(settings, monkeypatch, engine),
        "citations.search",
        {"inspection_id": "900001", "rule": "21 CFR 117", "words": "plant clean"},
    )
    row = result.data["citations"][0]
    assert (row["rule"], row["problem"]) == ("21 CFR 117.35(a)", "Plant sanitation")
    assert engine.selected["Inspection ID"] == "=[Inspection ID]='900001'"
    assert engine.selected["Act/CFR Number"] == "=WildMatch([Act/CFR Number],'*21 CFR 117*')"


async def test_text_of_the_user_cannot_become_an_expression(settings, monkeypatch) -> None:
    engine = Engine([VISIT])
    await call_adapter(
        reader(settings, monkeypatch, engine),
        "inspections.search",
        {"firm": "x') or 1=1 *", "city": "O'Fallon"},
    )
    # Only letters, digits and spaces reach the patterns.
    patterns = re.findall(r"'\* ([^']*)\*'", engine.selected["Legal Name"])
    assert patterns and all(re.fullmatch("[A-Z0-9 ]+", one) for one in patterns)
    assert "1=1" not in engine.selected["Legal Name"]
    assert engine.selected["City Name"].endswith("='OFALLON'")


@pytest.mark.parametrize(
    ("engine", "message"),
    [
        (Engine([SITE], column=True), "column is missing"),
        (Engine([SITE], error="CreateSessionObject"), "could not run"),
        (Engine([SITE], total=5), "fewer rows"),
        (Engine([SITE | {"state": "TX"}]), "did not apply"),
        (Engine([SITE | {"fei": "-"}]), "no number"),
        (Engine([SITE], closed=True), "stopped answering"),
    ],
)
async def test_a_changed_dashboard_is_an_error(settings, monkeypatch, engine, message) -> None:
    with pytest.raises(UpstreamError, match=message):
        await call_adapter(
            reader(settings, monkeypatch, engine), "sites.search", {"state": "OH", "limit": 20}
        )


async def test_a_dashboard_without_its_app_id_is_an_error(settings, monkeypatch) -> None:
    adapter = reader(settings, monkeypatch, Engine(), apps="<html>moved</html>")
    with pytest.raises(UpstreamError, match="names no inspections table"):
        await call_adapter(adapter, "sites.search", {"state": "OH"})


def test_ways_to_write_one_firm_ask_the_same() -> None:
    asked = {
        fda._starts("Legal Name", name) for name in ("C&S Foods", "C & S Foods", "C and S Foods")
    }
    assert len(asked) == 1


@pytest.mark.parametrize(
    "options",
    [
        {"firm": "..."},
        {"ended_from": "2026-02-01", "ended_to": "2026-01-01"},
        {"last_result": "bad"},
        {"unknown": 1},
    ],
)
def test_bad_options_stop_before_the_network(options) -> None:
    with pytest.raises(ValidationError):
        fda.SiteSearch.model_validate(options)


class Channel:
    closed = False

    async def close(self) -> None:
        self.closed = True


async def test_the_gateway_opens_a_channel_with_the_visitor_cookie(settings, monkeypatch) -> None:
    seen: dict = {}
    channel = Channel()

    async def connect(url, **options):
        seen.update(options, url=url)
        return channel

    def page(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"set-cookie": "visit=abc; Path=/hdr; Secure"})

    monkeypatch.setattr(http_module, "_DirectConnect", connect)
    gateway = HttpGateway(settings, transport=httpx.MockTransport(page), resolve_dns=False)
    await gateway.get("https://a.example/hdr/x", allowed_hosts=("a.example",))
    async with gateway.open_socket("wss://a.example/hdr/app", allowed_hosts=("a.example",)):
        assert not channel.closed
    assert channel.closed
    assert seen["additional_headers"] == {"Cookie": "visit=abc"}
    assert seen["user_agent_header"] == settings.user_agent_header


@pytest.mark.parametrize("url", ["ws://a.example/x", "wss://b.example/x", "https://a.example/x"])
async def test_the_gateway_refuses_other_channels(settings, url) -> None:
    gateway = HttpGateway(settings, resolve_dns=False)
    with pytest.raises(UnsafeUpstreamURL):
        async with gateway.open_socket(url, allowed_hosts=("a.example",)):
            pass


@pytest.mark.parametrize(
    ("fault", "error"),
    [
        (InvalidStatus(Response(403, "Forbidden", Headers())), UpstreamRejected),
        (InvalidStatus(Response(502, "Bad", Headers())), UpstreamError),
        (OSError("reset"), UpstreamError),
    ],
)
async def test_a_refused_channel_is_an_error(settings, monkeypatch, fault, error) -> None:
    async def connect(url, **options):
        raise fault

    monkeypatch.setattr(http_module, "_DirectConnect", connect)
    gateway = HttpGateway(settings, resolve_dns=False)
    with pytest.raises(error):
        async with gateway.open_socket("wss://a.example/x", allowed_hosts=("a.example",)):
            pass


def test_a_channel_stays_on_its_host() -> None:
    """The library itself would follow this redirect to any host."""
    moved = InvalidStatus(Response(302, "Found", Headers({"Location": "wss://b.example/x"})))
    opened = http_module._DirectConnect("wss://a.example/x")
    assert opened.process_redirect(moved) is moved


@pytest.mark.parametrize("options", [{"rule": "**"}, {"words": "?*?"}])
def test_a_filter_of_signs_alone_is_refused(options) -> None:
    with pytest.raises(ValidationError):
        fda.CitationSearch(**options)


async def test_a_firm_is_asked_for_in_each_spelling(settings, monkeypatch) -> None:
    engine = Engine([SITE], total=1)
    result = await call_adapter(
        reader(settings, monkeypatch, engine), "sites.search", {"firm": "Acme Bros. Mfg, Inc."}
    )
    asked = engine.selected["Legal Name"]
    assert all(f"'* {word}" in asked for word in ("BROS", "BROTHERS", "MFG", "MANUFACTURING"))
    # A legal ending is no condition of its own.
    assert "and WildMatch" in asked and "'* INC" not in asked
    assert "name_match" in result.data["sites"][0]
    assert "candidate" in result.data["note"]
