from __future__ import annotations

import gzip
import json
from collections import Counter
from pathlib import Path
from urllib.parse import urlsplit

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from pergamon.alternatives import alternative, routes
from pergamon.app import create_app
from pergamon.catalog import Catalog
from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.planning import PlanRequest, prepare
from pergamon.providers.portals import CatalogQuery, PortalAdapter, Publisher, RowQuery, publishers
from pergamon.providers.signals_sources import Domain, Prefix, PrefixAdapter
from pergamon.providers.snapshots import clear_snapshot_cache, load_csv_snapshot
from pergamon.research import validate_call

ROOT = Path(__file__).resolve().parents[1]


def test_paid_inventory_has_live_examples_and_explicit_limits(settings):
    with TestClient(create_app(settings)) as client:
        registry = client.app.state.registry
        paid = Catalog.load().search(status="paid_excluded", limit=500).entries
        assert len(paid) == 103 and len({e.category for e in paid}) == 12
        assert Counter(e.alternative.fit for e in paid) == {"partial": 74, "adjacent": 29}
        for entry in paid:
            assert entry.provider_id is None
            assert entry.alternative == alternative(entry.name)
        published = json.loads((ROOT / "docs/assets/alternatives.json").read_text())
        names = set()
        for group, row in zip(routes(), published, strict=True):
            labels = row.pop("names")
            assert row == group.model_dump(mode="json")
            for slug, name in zip(group.slugs, labels, strict=True):
                assert slug not in names
                names.add(slug)
                assert alternative(name) == group
                plan = prepare(
                    registry, PlanRequest(task=f"alternative to {slug}", inputs=group.example)
                )
                assert plan.route == "alternative" and plan.alternative == group
                assert group.value and group.missing in plan.guidance
                (call,) = plan.calls
                assert call.provider == group.provider and call.capability == group.capability
                assert call.options == group.example
                validate_call(registry, call)
        assert len(names) == 106


def test_alternative_does_not_silently_run_an_example(settings):
    with TestClient(create_app(settings)) as client:
        for name in ("Apollo alternative", "Free alternative to Apollo"):
            result = client.post("/v1/plan", json={"task": name}).json()
            assert result["route"] == "alternative" and not result["calls"]
            assert result["candidates"][0]["required"] == ["query"]
            assert "employee" in result["alternative"]["missing"]
        result = client.post("/v1/plan", json={"task": "alternative to Unknown service"}).json()
        assert result["route"] == "unmatched" and not result["calls"]
        result = client.post(
            "/v1/plan",
            json={
                "task": "alternative to Hunter",
                "inputs": {"domain": "not-a-mailbox@example.org"},
            },
        ).json()
        assert not result["calls"] and result["candidates"][0]["problems"]


def _key(provider, capability, options):
    return provider, capability, json.dumps(options, sort_keys=True)


def test_live_receipts_cover_published_examples():
    data = json.loads((ROOT / "docs/assets/providers.json").read_text())
    plugin = ROOT / "plugins/pergamon"
    manifest = json.loads((plugin / ".claude-plugin/plugin.json").read_text())
    declared = manifest["network"]["hosts"]
    assert len(declared) <= 256 and declared == sorted(set(declared))
    published = (plugin / "publisher-hosts.txt").read_text().splitlines()
    locations = {p.id: p.host for p in publishers()}
    assert len(locations) == len(set(locations.values())) == 1586
    assert published == sorted(locations.values())
    proofs = {}
    for group in ("publishers", "specialty", "alternatives"):
        hosts = set(published if group == "publishers" else declared)
        proofs[group] = set()
        for row in map(json.loads, (ROOT / f"docs/{group}-checks.jsonl").read_text().splitlines()):
            host = urlsplit(row["url"]).hostname
            assert host in hosts and row["http"] == 200 and row["records"] > 0
            assert len(row["first_id_sha256"]) == 64 and row["fetched_at"]
            if group == "publishers":
                assert host == locations[row["provider"]]
            proofs[group].add(_key(row["provider"], row["capability"], row["options"]))
    portal_examples = {
        _key(p["id"], op["id"], op["example"])
        for p in data
        if p["id"] in locations
        for op in p["operations"]
        # Column lookups and filters are checked by scripts/acceptance/sales/check_portals.py.
        if op["id"] != "datasets.describe"
    }
    assert portal_examples == proofs["publishers"]
    assert proofs["alternatives"] == {_key(r.provider, r.capability, r.example) for r in routes()}
    assert len({k[:2] for k in proofs["specialty"]}) == 72
    for fname in (
        "accounts",
        "charters",
        "civic",
        "markets",
        "commerce",
        "transit",
        "audience",
        "entertainment",
        "news",
        "science",
        "signals",
        "licenses",
    ):
        for item in json.loads((ROOT / f"scripts/cases/{fname}.json").read_text()):
            assert _key(**item) in proofs["specialty"]


def test_publisher_roundtrip_and_off_origin_rejection(settings):
    def respond(req):
        assert req.url.host == "data.cityofnewyork.us"
        if req.url.path == "/api/catalog/v1":
            assert (
                req.url.params["domains"] == req.url.host and req.url.params["only"] == "datasets"
            )
            host = req.url.host if req.url.params["q"] == "parking" else "elsewhere.invalid"
            return httpx.Response(
                200,
                json={
                    "resultSetSize": 1,
                    "results": [
                        {
                            "resource": {
                                "id": "693u-uax6",
                                "name": "Parking Meters Locations and Status",
                            },
                            "permalink": f"https://{host}/d/693u-uax6",
                        }
                    ],
                },
            )
        assert req.url.path == "/resource/693u-uax6.json"
        return httpx.Response(200, json=[{"meter": 1, "active": False}])

    app = create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    with TestClient(app) as api:

        def search(q):
            plan = api.post(
                "/v1/plan",
                json={
                    "task": "portal-data-cityofnewyork-us:datasets.search",
                    "inputs": {"query": q},
                },
            ).json()
            return api.post("/v1/records", json={"calls": plan["calls"]}).json()

        first = search("parking")
        follow = first["sources"][0]["records"][0]["detail"]
        assert follow["options"]["dataset_id"] == "693u-uax6"
        second = api.post("/v1/records", json={"calls": [follow]}).json()
        assert second["sources"][0]["records"][0]["facts"]["columns"] == {
            "meter": 1,
            "active": False,
        }
        wrong = search("unscoped")
        assert wrong["status"] == "failed" and wrong["record_count"] == 0


@pytest.mark.parametrize("platform", ["ckan", "opendatasoft", "socrata", "dataverse"])
async def test_malformed_response_never_becomes_an_empty_or_successful_catalog(settings, platform):
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, json={"error": "bad response"})
        ),
        resolve_dns=False,
    )
    try:
        a = PortalAdapter(
            http,
            Publisher(base="https://example.org", platform=platform, name="Test", country="US"),
        )
        with pytest.raises(UpstreamError):
            await a.execute("datasets.search", CatalogQuery(), request_id="unit")
    finally:
        await http.close()


def test_phone_and_domain_inputs_never_accept_full_contacts():
    assert Domain(domain="EXAMPLE.org").domain == "example.org"
    for domain in ("name@example.org", "https://example.org", "example.org/file"):
        with pytest.raises(ValidationError):
            Domain(domain=domain)
    with pytest.raises(ValidationError):
        Prefix(area_code="416", exchange="2011234")


async def test_ckan_datastore_rows_resolve_resource_from_package(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "example.org"
        if request.url.path == "/api/3/action/package_show":
            assert request.url.params["id"] == "pkg-1"
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "id": "pkg-1",
                        "resources": [
                            {"id": "res-0", "datastore_active": False},
                            {"id": "res-1", "datastore_active": True},
                        ],
                    },
                },
            )
        assert request.url.path == "/api/3/action/datastore_search"
        assert request.url.params["resource_id"] == "res-1"
        assert request.url.params["limit"] == "2"
        assert request.url.params["offset"] == "0"
        return httpx.Response(
            200,
            json={
                "success": True,
                "result": {"total": 1, "records": [{"code": "A1", "label": "first"}]},
            },
        )

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    adapter = PortalAdapter(
        http,
        Publisher(
            base="https://example.org",
            platform="ckan",
            name="Test CKAN",
            country="US",
            sample="pkg-1",
        ),
    )
    result = await adapter.execute(
        "records.query", RowQuery(dataset_id="pkg-1", limit=2), request_id="unit"
    )
    await http.close()
    assert result.data["resource_id"] == "res-1"
    assert result.data["records"] == [{"code": "A1", "label": "first"}]
    assert result.primitives[0].attributes["columns"]["label"] == "first"


async def test_a_prefix_is_missing_only_from_a_report_of_its_area(settings) -> None:
    head = "NPA,CO Code (NXX),Status,Company\n"

    async def ask(rows: str):
        reply = httpx.Response(200, text=head + rows)
        http = HttpGateway(
            settings, transport=httpx.MockTransport(lambda _: reply), resolve_dns=False
        )
        try:
            return await PrefixAdapter(http).execute(
                "prefixes.get", Prefix(area_code="416", exchange="555"), request_id="unit"
            )
        finally:
            await http.close()

    assert (await ask("416,555,In Service,Example Telecom\n")).data["Status"] == "In Service"
    with pytest.raises(ResourceNotFound):
        await ask("416,200,In Service,Example Telecom\n")
    for rows in ("", "(416),555,In Service,Example Telecom\n"):
        with pytest.raises(UpstreamError, match="not evidence"):
            await ask(rows)


async def test_a_snapshot_must_be_the_expected_file(settings) -> None:
    async def load(content: bytes, **options):
        clear_snapshot_cache()
        reply = httpx.Response(200, content=content)
        http = HttpGateway(
            settings, transport=httpx.MockTransport(lambda _: reply), resolve_dns=False
        )
        try:
            return await load_csv_snapshot(
                http,
                provider="Example",
                url="https://example.org/list.csv",
                allowed_hosts=("example.org",),
                columns=("name", "state"),
                **options,
            )
        finally:
            await http.close()
            clear_snapshot_cache()

    assert (await load(b"name,state\nA,OH\n")).rows == ({"name": "A", "state": "OH"},)
    packed = gzip.compress(b"name,state\nA,OH\n")
    assert len((await load(packed, gzip_encoded=True)).rows) == 1
    for content, options in (
        (b"<html>Sign in</html>", {}),
        (b"name,region\nA,OH\n", {}),
        (b"name,state\n", {}),
        (b"<html>Sign in</html>", {"gzip_encoded": True}),
        (packed[:-9], {"gzip_encoded": True}),
    ):
        with pytest.raises(UpstreamError):
            await load(content, **options)
