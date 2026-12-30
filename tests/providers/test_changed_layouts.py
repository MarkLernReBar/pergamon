"""A reply that cannot be read must raise. Only the publisher can say there is nothing."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers.accounts_sources import FinraBrokerCheckAdapter
from pergamon.providers.business_sources import ProPublicaNonprofitsAdapter
from pergamon.providers.finance_sources import FDICAdapter
from pergamon.providers.government import SECAdapter

SEARCHES: list[tuple[type[Any], str, dict[str, Any]]] = [
    (FinraBrokerCheckAdapter, "companies.search", {"hits": {"total": 0, "hits": []}}),
    (ProPublicaNonprofitsAdapter, "organizations.search", {"organizations": []}),
    (FDICAdapter, "institutions.search", {"meta": {"total": 0}, "data": []}),
    (SECAdapter, "companies.search", {"0": {"cik_str": 1, "title": "Example Inc", "ticker": "EX"}}),
]
IDS = ["finra", "propublica", "fdic", "sec"]


async def _search(settings: Any, adapter_type: type[Any], capability: str, body: Any) -> Any:
    ready = settings.model_copy(update={"contact_email": "tests@example.com"})
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=body))
    http = HttpGateway(ready, transport=transport, resolve_dns=False)
    adapter = adapter_type(ready, http) if adapter_type is SECAdapter else adapter_type(http)
    descriptor = next(c for c in adapter.describe().capabilities if c.id == capability)
    options = descriptor.input_model.model_validate(
        {"name" if adapter_type is FDICAdapter else "query": "No Such Company"}
    )
    try:
        return await adapter.execute(capability, options, request_id="test")
    finally:
        await http.close()


@pytest.mark.parametrize(("adapter_type", "capability", "empty"), SEARCHES, ids=IDS)
@pytest.mark.parametrize("changed", [{}, {"message": "We moved"}, {"data": {"rows": []}}])
async def test_a_changed_reply_is_an_error(
    settings, adapter_type, capability, empty, changed
) -> None:
    with pytest.raises(UpstreamError, match="not evidence"):
        await _search(settings, adapter_type, capability, changed)


@pytest.mark.parametrize(("adapter_type", "capability", "empty"), SEARCHES, ids=IDS)
async def test_a_true_empty_reply_stays_empty(settings, adapter_type, capability, empty) -> None:
    result = await _search(settings, adapter_type, capability, empty)
    assert result.primitives == []
