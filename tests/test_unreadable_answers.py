"""A publisher's reply that cannot be read must never look like an empty result.

Every operation gets three foreign replies with status 200: a block page, an unrelated JSON object
and an empty JSON object. Each one must raise. ALLOWED and OPEN name the exceptions.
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
}

# Known defects. Remove a line when its source is fixed. Do not add one for a new source.
OPEN = {
    "brasilapi:companies.get",
    "brreg-enhetsregisteret:companies.get",
    "brreg-enhetsregisteret:companies.search",
    "clinicaltrials:studies.get",
    "federalregister:documents.get",
    "finland-prh:companies.search",
    "fr-recherche-entreprises:companies.get",
    "fr-recherche-entreprises:companies.search",
    "frankfurter:currencies.list",
    "frankfurter:rates.latest",
    "frankfurter:rates.range",
    "ror:organizations.get",
    "ror:organizations.search",
    "treasury-fiscaldata:avg_interest_rates.series",
    "treasury-fiscaldata:debt_to_penny.series",
    "treasury-fiscaldata:rates_of_exchange.series",
    "uk-findthatcharity:organizations.get",
    "usaspending:awards.get",
    "web-tech:stack.detect",
    # Manifest sources: manifest.py reads a missing list as null.
    "cisa:kev.list",
    "crates:crates.get",
    "crates:crates.search",
    "dockerhub:repositories.search",
    "dockerhub:tags.list",
    "gutendex:books.search",
    "harvarddataverse:datasets.search",
    "inaturalist:observations.search",
    "inaturalist:taxa.search",
    "launchlibrary:events.upcoming",
    "launchlibrary:launches.upcoming",
    "maven:artifacts.search",
    "nasaimages:media.search",
    "nobelprize:laureates.search",
    "nobelprize:prizes.search",
    "npmjs:packages.search",
    "nuget:packages.search",
    "openverse:audio.search",
    "packagist:packages.search",
    "spaceflightnews:articles.search",
    "spaceflightnews:blogs.search",
    "usgs:earthquakes.search",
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
    assert silent - allowed - OPEN == set()
