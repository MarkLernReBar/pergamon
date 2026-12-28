"""A publisher's reply that cannot be read must never look like an empty result.

Every operation gets three foreign replies with status 200: a block page, an unrelated JSON object
and an empty JSON object. Each one must raise. ALLOWED names the exceptions.
"""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from conftest import call_adapter

from pergamon.config import Settings
from pergamon.errors import PergamonError, ResourceNotFound
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.providers.lakehouse import FoursquarePlacesAdapter, OverturePlacesAdapter
from pergamon.providers.portals import PortalAdapter
from pergamon.providers.technographics import WebTechAdapter

BLOCK_PAGE = (
    "<!DOCTYPE html><html><head><title>Attention Required</title></head>"
    "<body><h1>Sorry, you have been blocked</h1></body></html>"
)
REPLIES = {
    "block page": httpx.Response(200, html=BLOCK_PAGE),
    "other object": httpx.Response(200, json={"status": "ok", "message": "Moved", "version": 3}),
    "empty object": httpx.Response(200, json={}),
}

# These replies are true answers.
ALLOWED = {
    # These list our own data and contact nobody.
    "feeds:feeds.list": {*REPLIES},
    "job-ad-tools:tools.list": {*REPLIES},
    "company-site:software.signatures": {*REPLIES},
    "industry-directories:directories.find": {*REPLIES},
    "layoff-notices:states.list": {*REPLIES},
    "warn-notices:states.list": {*REPLIES},
    # These read files that ship with Pergamon and contact nobody.
    "health-record-systems:groups.search": {*REPLIES},
    "health-record-systems:hospitals.search": {*REPLIES},
    "health-record-systems:clinicians.lookup": {*REPLIES},
    # These answer refused, with null in place of a list, and say why.
    "company-site:claims.read": {"block page"},
    "company-site:site.software": {"block page"},
    # These publishers send {} when nothing fits or the ID is unknown.
    "adviews:commercials.get": {"empty object"},
    "coingecko:crypto.price": {"empty object"},
    "gdelt:news.search": {"empty object"},
    "internetarchive:items.get": {"empty object"},
    "osv:vulnerabilities.query": {"empty object"},
}


@pytest.mark.parametrize("reply", REPLIES)
async def test_a_foreign_reply_is_never_an_empty_answer(settings: Settings, reply: str) -> None:
    path = Path(__file__).parents[1] / "docs/assets/providers.json"
    examples = {
        f"{source['id']}:{operation['id']}": operation["example"]
        for source in json.loads(path.read_text(encoding="utf-8"))
        for operation in source["operations"]
    }
    sent = REPLIES[reply]
    http = HttpGateway(
        settings.model_copy(update={"contact_email": "a@example.com"}),
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, headers=sent.headers, content=sent.content)
        ),
        resolve_dns=False,
    )
    silent = set()
    platforms = set()
    try:
        for adapter in build_adapters(settings, http):
            if isinstance(adapter, (OverturePlacesAdapter, FoursquarePlacesAdapter)):
                # DuckDB httpfs reads remote Parquet directly without going through HttpGateway.
                continue
            if isinstance(adapter, PortalAdapter):
                # All portals of one platform share their code, so one of each is enough.
                pub = adapter.publisher
                if pub.platform in platforms or (pub.platform != "dataverse" and not pub.sample):
                    continue
                platforms.add(pub.platform)
            for capability in adapter.descriptor.capabilities:
                name = f"{adapter.provider_id}:{capability.id}"
                try:
                    await call_adapter(adapter, capability.id, examples[name])
                except ResourceNotFound:
                    silent.add(name)
                except PergamonError:
                    continue
                else:
                    silent.add(name)
    finally:
        await http.close()
    allowed = {name for name, replies in ALLOWED.items() if reply in replies}
    assert silent - allowed == set()


async def test_no_known_vulnerability_is_an_answer_and_another_shape_is_none(
    settings: Settings,
) -> None:
    """OSV sends an empty object for a package without one."""
    sent: dict[str, object] = {}
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda _: httpx.Response(200, json=sent)),
        resolve_dns=False,
    )
    [adapter] = [one for one in build_adapters(settings, http) if one.descriptor.id == "osv"]
    asked = {"package": "example", "ecosystem": "PyPI", "version": "1.0"}
    try:
        found = await call_adapter(adapter, "vulnerabilities.query", asked)
        assert found.data == {"vulnerabilities": [], "count": 0} and not found.primitives
        sent["message"] = "Moved"
        with pytest.raises(PergamonError):
            await call_adapter(adapter, "vulnerabilities.query", asked)
    finally:
        await http.close()


async def test_a_json_notice_in_place_of_a_homepage_shows_no_missing_tool(
    settings: Settings,
) -> None:
    """A tool that the headers name is still stated. A readable page without one is a real no."""
    replies = [
        httpx.Response(200, json={"message": "Moved"}),
        httpx.Response(200, json={"message": "Moved"}, headers={"server": "cloudflare"}),
        httpx.Response(200, html="<title>Example</title><p>We repair boats.</p>"),
    ]
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: replies[0]),
        resolve_dns=False,
    )
    adapter = WebTechAdapter(http)
    with pytest.raises(PergamonError, match="not evidence"):
        await call_adapter(adapter, "stack.detect", {"domain": "example.com"})
    replies.pop(0)
    named = await call_adapter(adapter, "stack.detect", {"domain": "example.com"})
    assert named.data["technology_count"] == 1  # type: ignore[index,call-overload]
    replies.pop(0)
    none = await call_adapter(adapter, "stack.detect", {"domain": "example.com"})
    assert none.data["technology_count"] == 0  # type: ignore[index,call-overload]
    await http.close()
