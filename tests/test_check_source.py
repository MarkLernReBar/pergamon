"""The contributor check: offline conventions, the live path, and the command line."""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

import httpx
import pytest
from pydantic import BaseModel, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, ProviderDescriptor
from pergamon.errors import ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.primitive_utils import PrimitiveMapperRegistry
from pergamon.providers.base import SourceAdapter
from pergamon.providers.factory import build_adapters

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"


@pytest.fixture(autouse=True)
def scripts_on_path(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(SCRIPTS))
    for key in [k for k in __import__("os").environ if k.startswith("PERGAMON_")]:
        monkeypatch.delenv(key)


class ThingOptions(BaseModel):
    id: str = Field(min_length=1, max_length=50)


class Thing(SourceAdapter):
    provider_id = "demo"

    def __init__(
        self,
        *,
        license: str | None = "CC0",
        attribution: str | None = "Demo",
        unconfigured: str | None = None,
        owns_primitives: bool = False,
    ) -> None:
        self._license = license
        self._attribution = attribution
        self._unconfigured = unconfigured
        self._owns = owns_primitives
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id="demo",
            name="Demo",
            description="A demonstration source.",
            homepage="https://demo.example",
            license=self._license,
            attribution=self._attribution,
            capabilities=(
                CapabilityDescriptor(
                    id="things.get", summary="One thing.", input_model=ThingOptions
                ),
            ),
        )

    def check_configuration(self) -> None:
        if self._unconfigured:
            raise ProviderNotConfigured(f"demo requires {self._unconfigured}")

    def primitive_capabilities(self) -> set[str]:
        return {"things.get"} if self._owns else set()

    async def execute(self, capability_id: str, options: BaseModel, *, request_id: str):
        return AdapterResult(data={}, source_urls=[])


def _conventions(**changes: object):
    import check_source as cs
    from live_verify import Case

    mappers = PrimitiveMapperRegistry()
    mappers.register("demo", "things.get", lambda *args: [])
    base = cs.Conventions(
        mappers=mappers,
        examples={("demo", "things.get"): {"id": "a"}},
        cases=[Case("demo", "things.get", {"id": "a"})],
        auth_cases={},
        categories={"demo": "Technology", "pypi": "Technology"},
        task_groups=[["pypi", "demo"]],
        env_names=frozenset({"PERGAMON_DEMO_TOKEN"}),
        manifests={},
    )
    return replace(base, **changes)


def _errors(adapter: SourceAdapter, conv) -> dict[str, str]:
    import check_source as cs

    found = [r for r in cs.check_offline(adapter, conv) if r.status == "error"]
    return {r.check: r.message for r in found}


def test_a_complete_contribution_passes() -> None:
    import check_source as cs

    results = cs.check_offline(Thing(), _conventions())
    assert [r.status for r in results if r.status != "ok"] == []
    assert {r.check for r in results} >= {
        "descriptor",
        "configuration",
        "catalog",
        "stale",
        "schema",
        "example",
        "primitives",
        "live-case",
    }


def test_each_missing_piece_names_the_file_to_fix() -> None:
    from live_verify import Case

    assert "scripts/export_explorer.py" in _errors(Thing(), _conventions(examples={}))["example"]
    assert "example" in _errors(Thing(), _conventions(examples={("demo", "things.get"): {"id": 3}}))
    unknown = _errors(Thing(), _conventions(examples={("demo", "things.get"): {"name": "a"}}))
    assert "Unknown capability options" in unknown["example"]
    assert (
        "generic Entity"
        in _errors(Thing(), _conventions(mappers=PrimitiveMapperRegistry()))["primitives"]
    )
    assert "keep one" in _errors(Thing(owns_primitives=True), _conventions())["primitives"]
    assert "live_verify" in _errors(Thing(), _conventions(cases=[]))["live-case"]
    bad_case = Case("demo", "things.get", {"id": ""})
    assert "case options" in _errors(Thing(), _conventions(cases=[bad_case]))["live-case"]
    assert "GROUPS" in _errors(Thing(), _conventions(categories={}))["catalog"]
    assert "tasks.json" in _errors(Thing(), _conventions(task_groups=[["pypi"]]))["catalog"]
    other = _conventions(categories={"demo": "Technology", "pypi": "Culture"})
    assert "task card starts with pypi" in _errors(Thing(), other)["catalog"]
    assert "license" in _errors(Thing(license=None), _conventions())["descriptor"]
    assert "attribution" in _errors(Thing(attribution=" "), _conventions())["descriptor"]


def test_stale_entries_are_reported_for_this_provider_only() -> None:
    from live_verify import Case

    mappers = PrimitiveMapperRegistry()
    mappers.register("demo", "things.get", lambda *args: [])
    mappers.register("demo", "things.gone", lambda *args: [])
    conv = _conventions(
        mappers=mappers,
        examples={("demo", "things.get"): {"id": "a"}, ("demo", "old.get"): {}, ("other", "x"): {}},
        cases=[Case("demo", "things.get", {"id": "a"}), Case("demo", "retired.get", {})],
    )
    import check_source as cs

    stale = [r.message for r in cs.check_offline(Thing(), conv) if r.check == "stale"]
    assert len(stale) == 3
    assert any("old.get" in m for m in stale) and not any("other" in m for m in stale)


def test_a_credential_must_be_documented_and_covered_by_the_live_runner() -> None:
    adapter = Thing(unconfigured="PERGAMON_DEMO_TOKEN")
    auth = {("demo", "things.get"): {"env": "PERGAMON_DEMO_TOKEN", "options": {"id": "a"}}}
    assert _errors(adapter, _conventions(auth_cases=auth)) == {}
    assert "AUTH_CASES" in _errors(adapter, _conventions())["configuration"]
    assert (
        ".env.example"
        in _errors(adapter, _conventions(auth_cases=auth, env_names=frozenset()))["configuration"]
    )
    wrong = {("demo", "things.get"): {"env": "PERGAMON_OTHER", "options": {"id": "a"}}}
    assert (
        "wants PERGAMON_DEMO_TOKEN"
        in _errors(adapter, _conventions(auth_cases=wrong))["configuration"]
    )
    assert (
        "names no PERGAMON_"
        in _errors(Thing(unconfigured="a token"), _conventions())["configuration"]
    )
    assert (
        "works without a credential"
        in _errors(Thing(), _conventions(auth_cases=auth))["configuration"]
    )


async def test_every_shipped_provider_passes_the_offline_check() -> None:
    import check_source as cs

    conv = cs.Conventions.load()
    with cs.clean_environment():
        http = HttpGateway(Settings(_env_file=None))
        try:
            adapters = build_adapters(Settings(_env_file=None), http)
        finally:
            await http.close()
        failures = [
            f"{adapter.provider_id}/{r.operation}: {r.check}: {r.message}"
            for adapter in adapters
            for r in cs.check_offline(adapter, conv)
            if r.status == "error"
        ]
    assert len(adapters) > 1000
    assert failures == []


def test_the_clean_environment_hides_and_restores_provider_settings(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import os

    import check_source as cs

    monkeypatch.setenv("PERGAMON_NPS_API_KEY", "x")
    with cs.clean_environment():
        assert "PERGAMON_NPS_API_KEY" not in os.environ
    assert os.environ["PERGAMON_NPS_API_KEY"] == "x"


def _good_body(**changes: JsonValue) -> dict[str, JsonValue]:
    body: dict[str, JsonValue] = {
        "provenance": {
            "source_urls": ["https://demo.example/things/a?q=1"],
            "license": "CC0",
            "attribution": "Demo",
        },
        "primitives": [
            {"id": "demo:a", "provider": "demo", "kind": "entity", "title": "Thing A", "url": "u"},
            {"id": "demo:b", "provider": "demo", "kind": "entity", "title": "Thing B", "url": "u"},
        ],
    }
    body.update(changes)
    return body


def test_a_response_with_usable_records_and_provenance_adds_no_findings() -> None:
    import check_source as cs

    assert cs.inspect_response("demo", "things.get", _good_body()) == []


@pytest.mark.parametrize(
    ("changes", "fragment"),
    [
        (
            {"primitives": [{"id": "x", "provider": "demo", "title": "demo things.get record 1"}]},
            "generic",
        ),
        (
            {
                "primitives": [
                    {
                        "id": "x",
                        "provider": "demo",
                        "kind": "entity",
                        "title": "T",
                        "entity_type": "demo.things.get",
                        "url": "u",
                    }
                ]
            },
            "generic",
        ),
        (
            {"primitives": [{"id": "x", "provider": "other", "title": "T", "url": "u"}]},
            "another provider",
        ),
        (
            {"primitives": [{"id": "x", "provider": "demo", "title": " ", "url": "u"}]},
            "empty id or title",
        ),
        (
            {
                "primitives": [
                    {"id": "x", "provider": "demo", "title": "A", "url": "u"},
                    {"id": "x", "provider": "demo", "title": "B", "url": "u"},
                ]
            },
            "repeat",
        ),
        ({"primitives": [{"id": "x", "provider": "demo", "title": "A"}]}, "only the source URL"),
        (
            {
                "provenance": {
                    "source_urls": ["http://demo.example/a"],
                    "license": "x",
                    "attribution": "y",
                }
            },
            "not https",
        ),
        (
            {
                "provenance": {
                    "source_urls": ["https://demo.example/a?api_key=1"],
                    "license": "x",
                    "attribution": "y",
                }
            },
            "credential-like",
        ),
        (
            {
                "provenance": {
                    "source_urls": ["https://demo.example"],
                    "license": "x",
                    "attribution": "",
                }
            },
            "no attribution",
        ),
        ({"primitives": None}, "no provenance or primitives"),
    ],
)
def test_each_unusable_response_is_named(changes: dict[str, JsonValue], fragment: str) -> None:
    import check_source as cs

    findings = cs.inspect_response("demo", "things.get", _good_body(**changes))
    assert any(fragment in f.message for f in findings), findings
    assert findings[0].status in {"error", "warning"}


PYPI_PAGE = {
    "info": {
        "name": "requests",
        "summary": "Python HTTP for Humans.",
        "home_page": "https://requests.readthedocs.io",
        "keywords": "http",
        "version": "2.0",
    }
}

PYPI_RELEASE = {
    "info": {
        "name": "uv",
        "version": "0.13.15",
        "release_url": "https://pypi.org/project/uv/0.13.15/",
        "requires_python": ">=3.8",
        "yanked": False,
    },
    "urls": [],
}


def _transport(handler: Callable[[httpx.Request], httpx.Response]) -> httpx.MockTransport:
    return httpx.MockTransport(handler)


async def test_live_check_passes_when_the_gateway_returns_typed_records(settings: Settings) -> None:
    import check_source as cs

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "/pypi/requests/json": PYPI_PAGE,
                "/pypi/uv/0.13.15/json": PYPI_RELEASE,
            }[request.url.path],
        )

    report = await cs.run(
        "pypi", live=True, settings=settings, http_transport=_transport(handler), resolve_dns=False
    )
    assert report is not None
    assert not report.failed(strict=False), report.results
    live = [r for r in report.results if r.check == "live"]
    assert [(r.operation, r.status) for r in live] == [
        ("packages.get", "ok"),
        ("releases.get", "ok"),
    ]
    assert "'requests'" in live[0].message
    assert "https://pypi.org/pypi/requests/json" in live[0].message
    assert "'uv 0.13.15'" in live[1].message
    assert "https://pypi.org/pypi/uv/0.13.15/json" in live[1].message
    assert sorted(seen) == [
        "https://pypi.org/pypi/requests/json",
        "https://pypi.org/pypi/uv/0.13.15/json",
    ]


@pytest.mark.parametrize(
    ("response", "package_reason", "release_reason"),
    [
        (httpx.Response(404, json={"message": "Not Found"}), "404", "404"),
        (httpx.Response(500, json={}), "500", "500"),
        (httpx.Response(429, headers={"Retry-After": "2700"}, json={}), "429", "429"),
        (httpx.Response(200, json={"info": {}}), "title", "['entity', 'name']"),
        (httpx.Response(200, text="<html>blocked</html>"), "upstream", "upstream"),
    ],
)
async def test_live_check_fails_with_a_readable_reason(
    settings: Settings, response: httpx.Response, package_reason: str, release_reason: str
) -> None:
    import check_source as cs

    report = await cs.run(
        "pypi",
        live=True,
        settings=settings,
        http_transport=_transport(lambda request: response),
        resolve_dns=False,
    )
    assert report is not None
    assert report.failed(strict=False)
    live = [r for r in report.results if r.check == "live"]
    assert [(r.operation, r.status) for r in live] == [
        ("packages.get", "error"),
        ("releases.get", "error"),
    ]
    for result, fragment in zip(live, (package_reason, release_reason), strict=True):
        assert fragment in result.message
        assert "Traceback" not in result.message


async def test_live_check_marks_a_missing_credential_unverified_and_never_calls_out(
    settings: Settings,
) -> None:
    import check_source as cs

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no upstream request is allowed without a credential")

    report = await cs.run(
        "courtlistener",
        live=True,
        settings=settings,
        http_transport=_transport(handler),
        resolve_dns=False,
    )
    assert report is not None
    live = [r for r in report.results if r.check == "live"]
    assert [r.status for r in live] == ["unverified"]
    assert (
        "PERGAMON_COURTLISTENER_TOKEN" in live[0].message
        or "provider_not_configured" in live[0].message
    )
    assert report.failed(strict=False)
    assert report.failed(strict=True)


def test_command_line_reports_a_passing_offline_check(capsys: pytest.CaptureFixture[str]) -> None:
    import check_source as cs

    assert cs.main(["crossref"]) == 0
    out = capsys.readouterr().out
    assert "crossref (Crossref): 7 operations, offline" in out
    assert "passed: 0 error" in out and "--live" in out


def test_command_line_json_and_strict_exit_codes(capsys: pytest.CaptureFixture[str]) -> None:
    import check_source as cs

    assert cs.main(["pypi", "--json"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["provider"] == "pypi" and report["live"] is False
    assert any(r["status"] == "warning" for r in report["results"])
    assert cs.main(["pypi", "--strict"]) == 1
    capsys.readouterr()


def test_command_line_rejects_an_unregistered_provider(capsys: pytest.CaptureFixture[str]) -> None:
    import check_source as cs

    assert cs.main(["crossrefs"]) == 2
    captured = capsys.readouterr()
    assert "Did you mean crossref" in captured.err
    assert "build_adapters()" in captured.err
    assert captured.out == ""
