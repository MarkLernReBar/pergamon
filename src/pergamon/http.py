from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import random
import re
import socket
import ssl
import sys
import time
from collections.abc import AsyncIterator, Iterable, Iterator, Mapping, Sequence
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from importlib import resources
from typing import Any, cast
from urllib.parse import urljoin, urlsplit

import httpx
from curl_cffi.requests import AsyncSession
from pydantic import JsonValue
from websockets.asyncio.client import ClientConnection, connect
from websockets.exceptions import InvalidStatus, ProxyError, WebSocketException

from pergamon import sec_access
from pergamon.config import Settings
from pergamon.errors import (
    NetworkRefused,
    PergamonError,
    UnsafeUpstreamURL,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
    UpstreamResponseTooLarge,
)

_TRANSIENT_STATUSES = {429, 500, 502, 503, 504}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
# Explicit Retry-After waits at or below this are slept out before one retry;
# longer cooldowns return promptly and put the host on an in-gateway cooldown.
_LONG_COOLDOWN_SECONDS = 30.0
# Retry slightly after the stated cooldown so a marginal clock never reattempts early.
_COOLDOWN_SAFETY_SECONDS = 0.1
# https://musicbrainz.org/doc/MusicBrainz_API/Rate_Limiting
# https://www.mediawiki.org/wiki/Wikimedia_APIs/Rate_limits
# Wikipedia editions and Wikidata share one client quota.
_WIKIMEDIA = "wikimedia"
_PUBLISHER_INTERVALS = {
    "musicbrainz.org": 1.0 + _COOLDOWN_SAFETY_SECONDS,
    _WIKIMEDIA: 60.0 / 200 + _COOLDOWN_SAFETY_SECONDS,
}


@dataclass(slots=True)
class Reads:
    """What one answer got from publishers: requests they answered, requests that failed after every
    retry, and the oldest file that was read before and is still held in memory.

    ``replied`` also counts a final no, such as 404 or 403. It tells when the publisher was read
    and not that it gave data. ``asked`` says that a request was tried at all.

    ``passing`` counts the failures that can be over at the next call. ``refused`` names the
    settings whose value a publisher answered with 401 or 403, and ``barred`` says that the network
    here refused a host. The same call cannot repair those two. ``rejected`` counts those of
    ``passing`` that a publisher turned down, such as a 403 without a key. One can end some day,
    but it gives no reason to ask again now."""

    answered: int = 0
    failed: int = 0
    replied: int = 0
    asked: bool = False
    held_since: datetime | None = None
    passing: int = 0
    rejected: int = 0
    refused: set[str] = field(default_factory=set)
    barred: bool = False

    @property
    def needs_a_change(self) -> bool:
        """Whether what is missing waits for a change here and not for the publisher."""
        return bool(self.refused or self.barred) and not self.passing

    @property
    def leaves_nothing(self) -> bool:
        """Whether nothing came, a change here is needed, and no part is worth another try now."""
        blocked = bool(self.refused or self.barred)
        return blocked and not self.answered and self.passing == self.rejected

    def forgive(self) -> None:
        """Another address gives the same answer and counts for itself."""
        self.failed = self.passing = self.rejected = 0
        self.refused, self.barred = set(), False

    def hold(self, read_at: datetime) -> None:
        if self.held_since is None or read_at < self.held_since:
            self.held_since = read_at

    def blame(self, errors: Iterable[BaseException | None]) -> None:
        """Note for each unread part whether it waits for a change here or can pass."""
        for error in errors:
            settings, barred = _what_to_change(error)
            self.refused.update(settings)
            self.barred |= barred
            if not (settings or barred):
                self.passing += 1
                self.rejected += isinstance(error, PergamonError) and not error.retryable

    def add(self, inner: Reads) -> None:
        """Take over what the work inside counted."""
        self.answered += inner.answered
        self.failed += inner.failed
        self.passing += inner.passing
        self.rejected += inner.rejected
        self.refused |= inner.refused
        self.barred |= inner.barred
        self.replied += inner.replied
        self.asked |= inner.asked
        if inner.held_since is not None:
            self.hold(inner.held_since)


_READS: ContextVar[Reads | None] = ContextVar("pergamon_reads", default=None)


@contextmanager
def count_reads() -> Iterator[Reads]:
    """Count the publisher reads of the work inside, also in the tasks that it starts."""
    outer = _READS.get()
    reads = Reads()
    token = _READS.set(reads)
    try:
        yield reads
    finally:
        _READS.reset(token)
        if outer is not None:
            outer.add(reads)


def note_held(read_at: datetime) -> None:
    """Say that a value read from its publisher at this time, and held since, helps to answer."""
    if (reads := _READS.get()) is not None:
        reads.hold(read_at)


def _what_to_change(error: BaseException | None) -> tuple[list[str], bool]:
    """The settings that an error or its cause names, and whether this network refused a host."""
    while error is not None:
        if isinstance(error, NetworkRefused):
            return [], True
        details = error.details if isinstance(error, PergamonError) else None
        if isinstance(details, dict) and (named := details.get("check_setting")):
            every = details.get("check_settings")
            return [str(one) for one in (every if isinstance(every, list) else [named])], False
        error = error.__cause__
    return [], False


def settings_to_check(error: BaseException) -> list[str]:
    """The settings that hold the key of a call that was answered with 401 or 403, if one did."""
    return _what_to_change(error)[0]


def waits_for_a_change(error: BaseException) -> bool:
    """Whether a refused key or a closed network explains the error. The same call fails too."""
    return any(_what_to_change(error))


def is_barred(error: BaseException) -> bool:
    """Whether the network here refused a host."""
    return _what_to_change(error)[1]


def note_unread(
    earlier: Reads | None = None,
    *,
    errors: Iterable[BaseException] = (),
    barred: bool = False,
) -> None:
    """Say that a part of the answer could not be read. For an adapter that catches the error and
    answers without that part. Such an answer is partial and never kept, so the same call can
    complete it.

    ``HttpGateway.request`` counts a failure by itself. A refusal such as 403, and a request that
    an adapter sends without it, count only when the adapter says so. ``earlier`` holds the reads
    of a value that was kept although a part of it failed.

    The part can come with the next call unless its error names a refused key or a closed network.
    Inside ``except`` that error is known. Elsewhere pass the ``errors``, or ``barred``."""
    if (reads := _READS.get()) is not None:
        reads.failed += 1
        if earlier is not None:
            reads.passing += earlier.passing
            reads.rejected += earlier.rejected
            reads.refused |= earlier.refused
            reads.barred |= earlier.barred
        elif barred:
            reads.barred = True
        else:
            reads.blame([*errors] or [sys.exc_info()[1]])


def note_errors(errors: Iterable[BaseException]) -> None:
    """Say why parts are missing. For an adapter that marks its own answer as partial, or raises
    one error for many."""
    if (reads := _READS.get()) is not None:
        reads.blame(errors)


def note_refused_key(setting: str) -> None:
    """Say that a publisher answered 401 or 403 to the value of this setting. For an adapter that
    answers from another place after ``replaceable``, which forgets the refusal."""
    if (reads := _READS.get()) is not None:
        reads.refused.add(setting)


@contextmanager
def replaceable() -> Iterator[None]:
    """Read here first when another address or method gives the same answer.

    If the block raises, its failed requests do not count, because the other way counts its own.
    Put only the first try inside, with its status check.
    """
    outer = _READS.get()
    reads = Reads()
    token = _READS.set(reads)
    try:
        yield
    except UpstreamError:
        reads.forgive()
        raise
    finally:
        _READS.reset(token)
        if outer is not None:
            outer.add(reads)


def _note_failed(*, barred: bool = False) -> None:
    if (reads := _READS.get()) is not None:
        reads.failed += 1
        reads.passing += not barred
        reads.barred |= barred


def _note_can_pass(*, rejected: bool = False) -> None:
    if (reads := _READS.get()) is not None:
        reads.passing += 1
        reads.rejected += rejected


def _own_keys(settings: Settings) -> dict[str, list[str]]:
    """The keys and tokens that the user has set, each with every setting that holds it."""
    held = {
        name: value
        for name, value in os.environ.items()
        if name.startswith("PERGAMON_") and name.endswith(("_TOKEN", "_KEY"))
    } | {
        f"PERGAMON_{name.upper()}": value
        for name, value in settings
        if name.endswith(("_token", "_key")) and isinstance(value, str)
    }
    names: dict[str, list[str]] = {}
    for name in sorted(held):
        names.setdefault(held[name], []).append(name)
    names.pop("", None)
    return names


# Parameters that carry a key, such as api_key. Any other one can hold a word that a key equals.
_KEY_PARAMETER = re.compile(r"(?:key|token)$", re.IGNORECASE)


def _refused_keys(
    result: HttpResult,
    headers: Mapping[str, str] | None,
    params: Mapping[str, str | int | float | bool | None] | None,
    settings: Settings,
) -> tuple[str, ...]:
    """The settings that hold the key of a call that was answered with 401 or 403.

    A 403 can also be a block that passes. It counts as one when no key was sent, or when the
    reply names a wait or a used up limit."""
    if result.status_code not in (401, 403):
        return ()
    limited = named_wait(result.header("retry-after")) is not None
    if result.status_code == 403 and (limited or result.header("x-ratelimit-remaining") == "0"):
        return ()
    keys = _own_keys(settings)
    sent = [*(headers or {}).values()]
    sent += [str(value) for name, value in (params or {}).items() if _KEY_PARAMETER.search(name)]
    # Some publishers want a word before the key, such as Bearer.
    return next((tuple(keys[last]) for v in sent if (last := v.split(" ")[-1]) in keys), ())


def _note_asked() -> None:
    if (reads := _READS.get()) is not None:
        reads.asked = True


def _note_answered(result: HttpResult) -> HttpResult:
    """Count a reply that brought something. A redirect, a refusal and an error brought nothing.

    A refusal or a missing page is still what the publisher says now."""
    status = result.status_code
    if (reads := _READS.get()) is not None:
        reads.answered += 200 <= status < 300
        reads.replied += status < 500 and status not in {*_REDIRECT_STATUSES, 408, 425, 429}
    return result


def _publisher(host: str) -> str:
    if publisher := sec_access.publisher(host):
        return publisher
    if host.endswith((".wikipedia.org", ".wikidata.org")):
        return _WIKIMEDIA
    return host


@dataclass(frozen=True, slots=True)
class HttpResult:
    url: str
    status_code: int
    headers: Mapping[str, str]
    content: bytes
    encoding: str
    # After 401 or 403, the settings that hold the key that was sent, such as PERGAMON_SAM_API_KEY.
    refused_keys: tuple[str, ...] = ()

    @property
    def text(self) -> str:
        return self.content.decode(self.encoding or "utf-8", errors="replace")

    def json(self) -> JsonValue:
        try:
            return cast(JsonValue, json.loads(self.text))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            # The status of an error page already said that nothing came.
            if self.status_code < 400 and (reads := _READS.get()) is not None:
                reads.failed += 1
                reads.passing += 1
                reads.answered = max(0, reads.answered - 1)
                reads.replied = max(0, reads.replied - 1)
            raise UpstreamError(
                "Upstream returned invalid JSON",
                upstream_status=self.status_code,
            ) from exc

    def source_url(self, credential: str | None = None) -> str:
        """Preserve the query for attribution, excluding upstream authentication."""
        if credential is None:
            return self.url
        return str(httpx.URL(self.url).copy_remove_param(credential))

    def header(self, name: str) -> str | None:
        return self.headers.get(name.lower())


def _host_matches(host: str, pattern: str) -> bool:
    host = host.lower().rstrip(".")
    pattern = pattern.lower().rstrip(".")
    if pattern.startswith("*."):
        suffix = pattern[1:]
        return host.endswith(suffix) and host != suffix[1:]
    return host == pattern


def _network_refused(host: str) -> NetworkRefused:
    return NetworkRefused(
        f"The proxy or network on this machine refused the connection to {host}. The publisher "
        "was not reached, so this says nothing about the record. Allow the host or use a tool "
        "that reads another one.",
        details={"host": host, "publisher_reached": False},
    )


def ensure_allowed_url(url: str, allowed_hosts: tuple[str, ...]) -> str:
    parsed = urlsplit(url)
    if parsed.scheme != "https":
        raise UnsafeUpstreamURL("Only HTTPS upstream URLs are allowed")
    if parsed.username or parsed.password:
        raise UnsafeUpstreamURL("Credentials in upstream URLs are not allowed")
    if parsed.port not in (None, 443):
        raise UnsafeUpstreamURL("Only the default HTTPS port is allowed")
    host = parsed.hostname
    if not host:
        raise UnsafeUpstreamURL("Upstream URL has no host")
    if not any(_host_matches(host, pattern) for pattern in allowed_hosts):
        raise UnsafeUpstreamURL(f"Upstream host is not allow-listed: {host}")
    return url


class HostLimiter:
    def __init__(self, *, concurrency: int, min_interval_seconds: float) -> None:
        self._concurrency = concurrency
        self._min_interval_seconds = min_interval_seconds
        self._semaphores: dict[str, asyncio.Semaphore] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_request_at: dict[str, float] = {}

    @asynccontextmanager
    async def slot(self, host: str) -> AsyncIterator[None]:
        limit = min(self._concurrency, 3) if host == _WIKIMEDIA else self._concurrency
        semaphore = self._semaphores.setdefault(host, asyncio.Semaphore(limit))
        lock = self._locks.setdefault(host, asyncio.Lock())
        async with semaphore:
            async with lock:
                now = asyncio.get_running_loop().time()
                wait_seconds = max(0.0, self._next_request_at.get(host, now) - now)
                if wait_seconds:
                    await asyncio.sleep(wait_seconds)
                now = asyncio.get_running_loop().time()
                interval = max(self._min_interval_seconds, _PUBLISHER_INTERVALS.get(host, 0))
                self._next_request_at[host] = (
                    max(now, self._next_request_at.get(host, now)) + interval
                )
            yield


class _DirectConnect(connect):
    """A WebSocket that stays on its host. The library would follow a redirect to any other."""

    def process_redirect(self, exc: Exception) -> Exception | str:
        return exc


def _trust() -> ssl.SSLContext:
    """The usual checks, plus the intermediate certificates that some public servers leave out.

    A browser fetches a missing one by itself. Each one here leads to a root of the usual list, so
    a server still has to prove who it is.
    """
    context = httpx.create_ssl_context()
    missing = resources.files("pergamon.data").joinpath("intermediates.pem")
    context.load_verify_locations(cadata=missing.read_text("ascii"))
    # Python 3.13 takes any certificate of the list as an end of the chain. Only a root is one here.
    context.verify_flags &= ~ssl.VERIFY_X509_PARTIAL_CHAIN
    return context


class HttpGateway:
    def __init__(
        self,
        settings: Settings,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve_dns: bool = True,
    ) -> None:
        # httpx logs whole addresses, and some sources take their key only in the address.
        logging.getLogger("httpx").setLevel(logging.WARNING)
        self._settings = settings
        self._resolve_dns = resolve_dns
        self._transport = transport
        self._browser: AsyncSession[Any] | None = None
        self._dns_cache: dict[str, float] = {}
        self._cooldown_until: dict[str, float] = {}
        self._limiter = HostLimiter(
            concurrency=settings.max_concurrency_per_host,
            min_interval_seconds=settings.min_host_interval_seconds,
        )
        self._client = httpx.AsyncClient(
            timeout=httpx.Timeout(settings.request_timeout_seconds),
            follow_redirects=False,
            transport=transport,
            verify=_trust() if transport is None else True,
            headers={
                "User-Agent": settings.user_agent_header,
            },
        )

    async def close(self) -> None:
        if self._browser is not None:
            await self._browser.close()
            self._browser = None
        await self._client.aclose()

    async def _check_dns(self, host: str) -> None:
        if not self._resolve_dns:
            return
        now = time.monotonic()
        if self._dns_cache.get(host, 0) > now:
            return
        try:
            infos = await asyncio.get_running_loop().getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except socket.gaierror as exc:
            raise UpstreamError(f"Could not resolve upstream host: {host}") from exc
        addresses = {info[4][0] for info in infos}
        if not addresses:
            raise UpstreamError(f"Upstream host resolved no addresses: {host}")
        for address in addresses:
            ip = ipaddress.ip_address(address)
            if not ip.is_global:
                raise UnsafeUpstreamURL(f"Upstream host resolves to a non-public address: {host}")
        self._dns_cache[host] = now + 300

    def _cooldown_remaining(self, host: str) -> float:
        until = self._cooldown_until.get(host)
        if until is None:
            return 0.0
        return max(0.0, until - asyncio.get_running_loop().time())

    def _record_cooldown(self, host: str, seconds: float) -> None:
        deadline = asyncio.get_running_loop().time() + seconds
        self._cooldown_until[host] = max(self._cooldown_until.get(host, 0.0), deadline)

    async def _request_once(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None,
        headers: Mapping[str, str] | None,
        json_body: JsonValue | None,
        form_body: Mapping[str, str] | str | None,
        allowed_hosts: tuple[str, ...],
        timeout_seconds: float | None = None,
        max_bytes: int | None = None,
    ) -> HttpResult:
        """Send one request. A failure here can still be repaired, so only ``request`` counts it."""
        limit = max_bytes or self._settings.max_response_bytes
        ensure_allowed_url(url, allowed_hosts)
        host = urlsplit(url).hostname or ""
        _note_asked()
        await self._check_dns(host)
        request_headers = dict(headers or {})
        if sec_access.is_sec_host(host):
            request_headers = {
                name: value
                for name, value in request_headers.items()
                if name.casefold() != "user-agent"
            }
            request_headers["User-Agent"] = sec_access.user_agent(self._settings)
        publisher = _publisher(host)
        if publisher in {"musicbrainz.org", _WIKIMEDIA}:
            request_headers["User-Agent"] = (
                f"{self._settings.user_agent_header} (https://github.com/MarkLernReBar/pergamon)"
            )
        request = self._client.build_request(
            method,
            url,
            params=params,
            headers=request_headers,
            json=json_body if form_body is None else None,
            data=None if isinstance(form_body, str) else form_body,
            content=form_body if isinstance(form_body, str) else None,
        )
        if timeout_seconds is not None:
            request.extensions["timeout"] = httpx.Timeout(timeout_seconds).as_dict()
        async with self._limiter.slot(publisher):
            # Another caller may have received a cooldown while we waited for this slot.
            remaining = self._cooldown_remaining(publisher)
            if remaining and sec_access.is_sec_host(host):
                raise sec_access.rate_blocked(remaining)
            if remaining:
                raise UpstreamRateLimited(
                    f"Upstream host is inside an explicit Retry-After cooldown: {host}",
                    retry_after=math.ceil(remaining),
                )
            try:
                response = await self._client.send(request, stream=True)
            except BaseException:
                await self._drop_failed_tunnels()
                raise
            try:
                if response.status_code in {429, 503}:
                    wait = named_wait(response.headers.get("retry-after"))
                    if wait is not None:
                        self._record_cooldown(publisher, wait)
                content_length = response.headers.get("content-length")
                if content_length and int(content_length) > limit:
                    raise UpstreamResponseTooLarge("Upstream response exceeds the size limit")
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > limit:
                        raise UpstreamResponseTooLarge("Upstream response exceeds the size limit")
                    chunks.append(chunk)
                content = b"".join(chunks)
                if sec_access.is_sec_host(host) and sec_access.is_rate_block(
                    response.status_code, content
                ):
                    self._record_cooldown(publisher, sec_access.BLOCK_SECONDS)
                return _note_answered(
                    HttpResult(
                        url=str(response.url),
                        status_code=response.status_code,
                        headers={key.lower(): value for key, value in response.headers.items()},
                        content=content,
                        encoding=response.charset_encoding or "utf-8",
                    )
                )
            finally:
                await response.aclose()

    async def _drop_failed_tunnels(self) -> None:
        """Give back the places of proxy tunnels whose TLS handshake failed.

        httpcore keeps such a tunnel in its pool as busy, although no request holds it. A hundred
        of them would fill the pool and stop every later request to any host.
        """
        for transport in (self._client._transport, *self._client._mounts.values()):
            pool = getattr(transport, "_pool", None)
            connections = getattr(pool, "_connections", [])
            held = {id(request.connection) for request in getattr(pool, "_requests", [])}
            for tunnel in list(connections):
                if tunnel not in connections:
                    continue  # Another request gave this place back while a tunnel was closing.
                if getattr(tunnel, "_connected", True) is False and id(tunnel) not in held:
                    connections.remove(tunnel)
                    await tunnel.aclose()

    async def _browser_request_once(
        self,
        method: str,
        url: str,
        *,
        params: Mapping[str, str | int | float | bool | None] | None,
        headers: Mapping[str, str] | None,
        allowed_hosts: tuple[str, ...],
        timeout_seconds: float | None = None,
    ) -> HttpResult:
        """Fetch public HTML with a browser TLS stack when plain httpx is challenged.

        The same fixed-host allow-list, DNS check, host limiter, cooldown and byte
        budget apply. Redirects remain disabled and are handled by ``request``.
        """
        from curl_cffi.requests.exceptions import RequestException
        from curl_cffi.requests.exceptions import Timeout as CurlTimeout

        ensure_allowed_url(url, allowed_hosts)
        host = urlsplit(url).hostname or ""
        _note_asked()
        await self._check_dns(host)
        request_headers = dict(headers or {})
        if sec_access.is_sec_host(host):
            request_headers["User-Agent"] = sec_access.user_agent(self._settings)
        publisher = _publisher(host)
        if self._browser is None:
            self._browser = AsyncSession(impersonate="safari")
        async with self._limiter.slot(publisher):
            remaining = self._cooldown_remaining(publisher)
            if remaining and sec_access.is_sec_host(host):
                raise sec_access.rate_blocked(remaining)
            if remaining:
                raise UpstreamRateLimited(
                    f"Upstream host is inside an explicit Retry-After cooldown: {host}",
                    retry_after=math.ceil(remaining),
                )
            if method != "GET":
                raise UpstreamError("Browser upstream requests support GET only")
            browser_params = (
                {key: str(value) for key, value in params.items() if value is not None}
                if params
                else None
            )
            try:
                response = await self._browser.request(
                    "GET",
                    url,
                    params=browser_params,
                    headers=request_headers,
                    timeout=timeout_seconds or self._settings.request_timeout_seconds,
                    allow_redirects=False,
                )
            except CurlTimeout as exc:
                raise httpx.TimeoutException("Browser upstream request timed out") from exc
            except RequestException as exc:
                if "CONNECT tunnel failed" in str(exc) or "from proxy" in str(exc):
                    # The status comes first, as in httpx's own error, so that a proxy fault is
                    # told apart from a refusal.
                    status = re.search(r"(?:response|code) (\d{3})", str(exc))
                    raise httpx.ProxyError(
                        f"{status[1] if status else '403'} from the proxy"
                    ) from exc
                raise httpx.NetworkError("Browser upstream request failed") from exc
        content = response.content or b""
        if len(content) > self._settings.max_response_bytes:
            raise UpstreamResponseTooLarge("Upstream response exceeds the size limit")
        return _note_answered(
            HttpResult(
                url=str(response.url),
                status_code=response.status_code,
                headers={key.lower(): value for key, value in response.headers.items()},
                content=content,
                encoding=getattr(response, "encoding", None) or "utf-8",
            )
        )

    async def request(
        self,
        method: str,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        json_body: JsonValue | None = None,
        form_body: Mapping[str, str] | str | None = None,
        max_redirects: int = 3,
        timeout_seconds: float | None = None,
        browser: bool = False,
        max_bytes: int | None = None,
    ) -> HttpResult:
        """Read one address with bounded retries. A failure counts for the answer it is part of."""
        try:
            result = await self._request(
                method,
                url,
                allowed_hosts=allowed_hosts,
                params=params,
                headers=headers,
                json_body=json_body,
                form_body=form_body,
                max_redirects=max_redirects,
                timeout_seconds=timeout_seconds,
                browser=browser,
                max_bytes=max_bytes,
            )
        except UpstreamError as exc:
            if exc.retryable or isinstance(exc, NetworkRefused):
                _note_failed(barred=isinstance(exc, NetworkRefused))
            raise
        except asyncio.CancelledError:
            # A time limit of the adapter. The next call can be faster.
            _note_can_pass()
            raise
        if result.status_code in _TRANSIENT_STATUSES:
            _note_failed()
        if names := _refused_keys(result, headers, params, self._settings):
            for name in names:
                note_refused_key(name)
            return replace(result, refused_keys=names)
        if result.status_code in (401, 403):
            _note_can_pass(rejected=True)
        return result

    async def _request(
        self,
        method: str,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        params: Mapping[str, str | int | float | bool | None] | None,
        headers: Mapping[str, str] | None,
        json_body: JsonValue | None,
        form_body: Mapping[str, str] | str | None,
        max_redirects: int,
        timeout_seconds: float | None,
        browser: bool,
        max_bytes: int | None,
    ) -> HttpResult:
        current_method = method.upper()
        current_url = url
        current_body = json_body
        current_form = form_body
        attempts = 4 if current_method in {"GET", "HEAD"} else 1

        for redirect_index in range(max_redirects + 1):
            result: HttpResult | None = None
            for attempt in range(attempts):
                try:
                    if browser and self._transport is None:
                        result = await self._browser_request_once(
                            current_method,
                            current_url,
                            params=params if redirect_index == 0 else None,
                            headers=headers,
                            allowed_hosts=allowed_hosts,
                            timeout_seconds=timeout_seconds,
                        )
                    else:
                        result = await self._request_once(
                            current_method,
                            current_url,
                            params=params if redirect_index == 0 else None,
                            headers=headers,
                            json_body=current_body,
                            form_body=current_form,
                            allowed_hosts=allowed_hosts,
                            timeout_seconds=timeout_seconds,
                            max_bytes=max_bytes,
                        )
                except httpx.ProxyError as exc:
                    host = urlsplit(current_url).hostname or ""
                    if not str(exc).lstrip().startswith("5"):
                        # A rule of this network. Asking again cannot change it.
                        raise _network_refused(host) from exc
                    if attempt + 1 >= attempts:
                        raise UpstreamError(
                            f"Upstream request failed: the proxy could not reach {host}"
                        ) from exc
                    await asyncio.sleep(self._retry_delay(attempt))
                    continue
                except (
                    httpx.TimeoutException,
                    httpx.NetworkError,
                    httpx.RemoteProtocolError,
                ) as exc:
                    if attempt + 1 >= attempts:
                        host = urlsplit(current_url).hostname or ""
                        what = (
                            "did not answer in time"
                            if isinstance(exc, httpx.TimeoutException)
                            else "could not be reached"
                        )
                        raise UpstreamError(f"Upstream request failed: {host} {what}") from exc
                    await asyncio.sleep(self._retry_delay(attempt))
                    continue
                except httpx.DecodingError as exc:
                    # The body does not fit the compression that the publisher names.
                    host = urlsplit(current_url).hostname or ""
                    raise UpstreamError(
                        f"Upstream request failed: the answer of {host} could not be read"
                    ) from exc
                if result.status_code not in _TRANSIENT_STATUSES or attempt + 1 >= attempts:
                    break
                wait_seconds: float | None = None
                retry_after = result.header("retry-after")
                if result.status_code in {429, 503} and retry_after:
                    wait_seconds = named_wait(retry_after)
                if wait_seconds is None:
                    await asyncio.sleep(self._retry_delay(attempt))
                    continue
                if wait_seconds > _LONG_COOLDOWN_SECONDS:
                    break
                await asyncio.sleep(wait_seconds + _COOLDOWN_SAFETY_SECONDS)
            if result is None:
                raise UpstreamError("Upstream request failed")

            if result.status_code not in _REDIRECT_STATUSES:
                return result
            location = result.header("location")
            if not location:
                return result
            if redirect_index >= max_redirects:
                raise UpstreamError("Too many upstream redirects")
            current_url = urljoin(current_url, location)
            ensure_allowed_url(current_url, allowed_hosts)
            if result.status_code == 303 or (
                result.status_code in {301, 302} and current_method == "POST"
            ):
                current_method = "GET"
                current_body = None
                current_form = None
                attempts = 4

        raise UpstreamError("Upstream request failed")

    @staticmethod
    def _retry_after_seconds(retry_after: str) -> float | None:
        """Valid Retry-After wait in whole seconds (integer or HTTP date), else None."""
        value = retry_after.strip()
        if value.isascii() and value.isdigit():
            seconds = float(value)
            return seconds if math.isfinite(seconds) else None
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max((retry_at - datetime.now(UTC)).total_seconds(), 0.0)

    @staticmethod
    def _retry_delay(attempt: int) -> float:
        """Exponential fallback for transient failures without a valid Retry-After."""
        return float(min(0.5 * (2**attempt), 2.0) + random.uniform(0, 0.1))

    async def get(
        self,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
        browser: bool = False,
        max_bytes: int | None = None,
    ) -> HttpResult:
        """Read one address. ``max_bytes`` is for a known large file from a fixed address."""
        return await self.request(
            "GET",
            url,
            allowed_hosts=allowed_hosts,
            params=params,
            headers=headers,
            timeout_seconds=timeout_seconds,
            browser=browser,
            max_bytes=max_bytes,
        )

    async def post_json(
        self,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        json_body: JsonValue,
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResult:
        return await self.request(
            "POST",
            url,
            allowed_hosts=allowed_hosts,
            params=params,
            headers=headers,
            json_body=json_body,
            timeout_seconds=timeout_seconds,
        )

    @asynccontextmanager
    async def open_socket(
        self, url: str, *, allowed_hosts: tuple[str, ...], timeout_seconds: float | None = None
    ) -> AsyncIterator[ClientConnection]:
        """Open a WebSocket for a public dashboard that has no plain HTTP reply.

        The same allow-list, DNS check, host limiter and byte budget apply. Cookies that this host
        set on an earlier plain request go along. Redirects are not followed.
        """
        if not url.startswith("wss://"):
            raise UnsafeUpstreamURL("Only secure WebSocket upstream URLs are allowed")
        ensure_allowed_url("https://" + url.removeprefix("wss://"), allowed_hosts)
        host = urlsplit(url).hostname or ""
        _note_asked()
        await self._check_dns(host)
        cookies = httpx.Request("GET", "https://" + url.removeprefix("wss://"))
        self._client.cookies.set_cookie_header(cookies)
        sent = cookies.headers.get("cookie")
        wait = timeout_seconds or self._settings.request_timeout_seconds
        async with self._limiter.slot(_publisher(host)):
            try:
                socket_ = await _DirectConnect(
                    url,
                    user_agent_header=self._settings.user_agent_header,
                    additional_headers={"Cookie": sent} if sent else None,
                    open_timeout=wait,
                    max_size=self._settings.max_response_bytes,
                )
            except InvalidStatus as exc:
                if exc.response.status_code in _TRANSIENT_STATUSES:
                    _note_failed()
                status = exc.response.status_code
                kind = UpstreamRejected if 400 <= status < 500 else UpstreamError
                raise kind(f"{host} returned HTTP {status}", upstream_status=status) from exc
            except ProxyError as exc:
                _note_failed(barred=True)
                raise _network_refused(host) from exc
            except (OSError, TimeoutError, WebSocketException) as exc:
                _note_failed()
                raise UpstreamError(f"Upstream request failed: {host} opened no channel") from exc
        if (reads := _READS.get()) is not None:
            reads.answered += 1
            reads.replied += 1
        try:
            yield socket_
        except (OSError, TimeoutError, WebSocketException) as exc:
            _note_failed()
            raise UpstreamError(f"Upstream request failed: {host} closed the channel") from exc
        finally:
            await socket_.close()

    async def post_form(
        self,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        form: Mapping[str, str],
        params: Mapping[str, str | int | float | bool | None] | None = None,
        headers: Mapping[str, str] | None = None,
        timeout_seconds: float | None = None,
    ) -> HttpResult:
        return await self.request(
            "POST",
            url,
            allowed_hosts=allowed_hosts,
            params=params,
            headers=headers,
            form_body=form,
            timeout_seconds=timeout_seconds,
        )

    async def post_text(
        self,
        url: str,
        *,
        allowed_hosts: tuple[str, ...],
        text: str,
        headers: Mapping[str, str],
        timeout_seconds: float | None = None,
    ) -> HttpResult:
        """Send a body that is no form and no JSON, such as a SOAP request."""
        return await self.request(
            "POST",
            url,
            allowed_hosts=allowed_hosts,
            headers=headers,
            form_body=text,
            timeout_seconds=timeout_seconds,
        )


def named_wait(retry_after: str | None) -> float | None:
    """The seconds that a Retry-After header asks for. Zero, or a time that is over, is no wait."""
    return HttpGateway._retry_after_seconds(retry_after or "") or None


def named_settings(names: Sequence[str]) -> dict[str, JsonValue]:
    """The settings to check, as they stand in the details of an error."""
    if not names:
        return {}
    every: dict[str, JsonValue] = {"check_settings": [*names]} if len(names) > 1 else {}
    return {"check_setting": names[0], **every}


def _with_the_key_in(names: Sequence[str]) -> str:
    """A key can be right and still not open one table, so this asks for a look and blames none."""
    return f"a call with the key in {' and '.join(names)}, so check it"


def ensure_success(result: HttpResult, *, provider: str) -> None:
    if 200 <= result.status_code < 300:
        return
    if result.status_code == 403 and sec_access.is_sec_host(urlsplit(result.url).hostname or ""):
        raise sec_access.refused(result.content)
    wait = named_wait(result.header("retry-after"))
    retry_seconds = math.ceil(wait) if wait is not None else None
    if result.status_code == 429:
        raise UpstreamRateLimited(
            f"{provider} rate-limited the request",
            retry_after=retry_seconds,
            upstream_status=result.status_code,
        )
    error = (
        UpstreamRejected
        if 400 <= result.status_code < 500 and result.status_code not in (408, 425)
        else UpstreamError
    )
    raise error(
        f"{provider} returned HTTP {result.status_code}"
        + (f" to {_with_the_key_in(result.refused_keys)}" if result.refused_keys else ""),
        upstream_status=result.status_code,
        headers={"Retry-After": str(retry_seconds)} if retry_seconds is not None else None,
        details=named_settings(result.refused_keys) or None,
    )
