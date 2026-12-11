from __future__ import annotations

import socket

import pytest

from pergamon.errors import UnsafeUpstreamURL
from pergamon.http import HttpGateway


async def test_dns_check_accepts_public_addresses(settings, monkeypatch) -> None:
    async def fake_getaddrinfo(self, host, port, type=0):  # noqa: ANN001, ANN202
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("93.184.216.34", 443))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    http = HttpGateway(settings, resolve_dns=True)
    await http._check_dns("example.com")
    await http.close()


async def test_dns_check_rejects_private_addresses(settings, monkeypatch) -> None:
    async def fake_getaddrinfo(self, host, port, type=0):  # noqa: ANN001, ANN202
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.0.0.5", 443))]

    monkeypatch.setattr("asyncio.BaseEventLoop.getaddrinfo", fake_getaddrinfo)
    http = HttpGateway(settings, resolve_dns=True)
    with pytest.raises(UnsafeUpstreamURL):
        await http._check_dns("internal.example.com")
    await http.close()
