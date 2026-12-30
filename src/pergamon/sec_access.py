"""How every provider reaches the SEC: who is asking, and what a refusal means.

The SEC asks automated tools to name themselves and a contact in the User-Agent header and to stay
under ten requests a second over all of its hosts (https://www.sec.gov/os/accessing-edgar-data).
The gateway sets the header on each request to an SEC host, so no provider sets its own.
"""

from __future__ import annotations

import math

from pergamon.config import Settings
from pergamon.errors import (
    ProviderNotConfigured,
    UpstreamError,
    UpstreamRateLimited,
    UpstreamRejected,
)

EDGAR_HOSTS = frozenset({"www.sec.gov", "data.sec.gov", "efts.sec.gov"})
# The three hosts share one limit, so one pause covers all of them.
EDGAR = "sec.gov"
# The adviser site and its report and search hosts are run apart from EDGAR and pause apart from it.
ADVISERS = "adviserinfo.sec.gov"
# A blocked address may ask again once it has kept below the limit for ten minutes.
BLOCK_SECONDS = 600


def is_sec_host(host: str) -> bool:
    return host == EDGAR or host.endswith(f".{EDGAR}")


def publisher(host: str) -> str | None:
    """The group of SEC hosts that this host shares its limit and its pause with."""
    if host in EDGAR_HOSTS:
        return EDGAR
    return ADVISERS if host == ADVISERS or host.endswith(f".{ADVISERS}") else None


def user_agent(settings: Settings) -> str:
    """The tool and the contact, as in "Pergamon/1.0 you@example.org"."""
    contact = settings.contact_email or "(https://github.com/MarkLernReBar/pergamon)"
    return f"{settings.user_agent_header} {contact}"


def require_contact(settings: Settings, name: str) -> None:
    if not settings.contact_email:
        raise ProviderNotConfigured(
            f"{name} requires PERGAMON_CONTACT_EMAIL so requests identify a contact"
        )


def is_rate_block(status: int, body: bytes) -> bool:
    return status == 403 and b"request rate threshold exceeded" in body.lower()


def rate_blocked(seconds: float = BLOCK_SECONDS, *, status: int | None = None) -> UpstreamError:
    minutes = max(1, math.ceil(seconds / 60))
    wait = "ten minutes" if minutes == 10 else f"{minutes} minute{'' if minutes == 1 else 's'}"
    return UpstreamRateLimited(
        "The SEC blocks this network for sending too many requests (Request Rate Threshold "
        f"Exceeded). Wait {wait} before the next SEC request, or use another network. A shared or "
        "cloud network can be blocked by the requests of others",
        retry_after=math.ceil(seconds),
        upstream_status=status,
    )


def refused(body: bytes) -> UpstreamError:
    """What an HTTP 403 from the SEC means for the person who asked."""
    if is_rate_block(403, body):
        return rate_blocked(status=403)
    return UpstreamRejected(
        "The SEC refused the request with HTTP 403. It asks each tool to name a contact, which "
        "Pergamon takes from PERGAMON_CONTACT_EMAIL. It may not accept that address, or it may "
        "limit a shared or cloud network. Check the address, or run Pergamon on your own network",
        upstream_status=403,
    )
