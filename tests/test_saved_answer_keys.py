"""The names that callers read from three saved searches, whole and shortened. Made-up rows.

Each row stands once with every column and once with only what a publisher must give. ``execute``
says which fields are null and which are missing. ``read_records`` leaves a null out, and names in
``not_shown`` what only the whole row has.
"""

from __future__ import annotations

import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx
import pytest

from pergamon.config import Settings
from pergamon.contracts import ExecuteResponse
from pergamon.errors import InvalidOptions
from pergamon.http import HttpGateway
from pergamon.local import AsyncLocal
from pergamon.providers import sba_loans
from pergamon.research import RecordCall, SourceResult

sys.path.insert(0, str(Path(__file__).parent / "providers"))
import test_sba_loans as sba  # noqa: E402
from old_calls import call  # noqa: E402

Handler = Callable[[httpx.Request], httpx.Response]


async def both(
    settings: Settings, handler: Handler, operation: str, **options: Any
) -> tuple[ExecuteResponse, SourceResult]:
    whole = await call(settings, handler, operation, **options)
    provider, _, capability = operation.partition(":")
    asked = RecordCall(provider=provider, capability=capability, options=options)
    transport = httpx.MockTransport(handler)
    async with AsyncLocal(settings=settings, transport=transport, resolve_dns=False) as local:
        return whole, (await local.read_records(asked)).sources[0]


def washington(request: httpx.Request) -> httpx.Response:
    full = {
        "contractorlicensenumber": "EXAMPLE111AA",
        "businessname": "EXAMPLE ELECTRIC LLC",
        "ubi": "600000001",
        "contractorlicensetypecode": "EC",
        "contractorlicensetypecodedesc": "ELECTRICAL CONTRACTOR",
        "contractorlicensestatus": "ACTIVE",
        "statuscode": "A",
        "licenseeffectivedate": "2012-01-10T00:00:00.000",
        "licenseexpirationdate": "2099-01-11T00:00:00.000",
    }
    bare = {"contractorlicensenumber": "EXAMPLE222BB", "businessname": "EXAMPLE ELECTRIC INC"}
    same = request.url.params["$where"].startswith("ubi in")
    return httpx.Response(200, json=[full] if same else [full, bare])


async def test_washington_contractors(settings: Settings) -> None:
    whole, short = await both(
        settings,
        washington,
        "business-licenses:contractors.washington",
        query="Example Electric",
        limit=2,
    )
    full, bare = whole.data["licenses"]
    assert (full["license_number"], full["business_name"]) == (
        "EXAMPLE111AA",
        "EXAMPLE ELECTRIC LLC",
    )
    assert (full["status"], full["expiration_date"]) == ("ACTIVE", "2099-01-11")
    # A column that the state leaves blank is no key at all, and this table has no place to give.
    assert not {"status", "expiration_date", "ubi"} & bare.keys()
    assert not {"records", "registration_number", "location"} & {*whole.data, *full}
    assert whole.primitives[0].location is None
    first, second = short.records
    assert first.title == "EXAMPLE ELECTRIC LLC"
    assert first.identifiers == {"contractor_license_number": "EXAMPLE111AA", "ubi": "600000001"}
    assert first.facts["license_number"] == "EXAMPLE111AA"
    assert second.identifiers == {"contractor_license_number": "EXAMPLE222BB"}
    assert "status" not in second.facts


def propublica(_: httpx.Request) -> httpx.Response:
    full = {"ein": 120000001, "strein": "12-0000001", "name": "Example Relief Fund",
            "city": "Dayton", "state": "OH", "ntee_code": "T21"}  # fmt: skip
    bare = {"ein": 120000002, "name": "Example Relief Guild", "city": None, "state": None}
    return httpx.Response(200, json={"total_results": 2, "organizations": [full, bare]})


@pytest.mark.parametrize("more", [{}, {"state": "OH"}])
async def test_nonprofits(settings: Settings, more: dict[str, str]) -> None:
    operation = "propublica-nonprofits:organizations.search"
    whole, short = await both(settings, propublica, operation, query="Example Relief", **more)
    full, bare = whole.data["records"]
    assert full["registration_number"] == full["identifiers"]["ein"] == "12-0000001"
    assert full["location"] == "Dayton, OH"
    assert bare["registration_number"] == bare["identifiers"]["ein"] == "12-0000002"
    assert bare["location"] is None  # Null stays a key here.
    assert "licenses" not in whole.data
    first, second = short.records
    assert first.identifiers["ein"] == "12-0000001" and first.facts["location"] == "Dayton, OH"
    assert second.identifiers == {"ein": "12-0000002"} and "location" not in second.facts
    # The number stands once in a short record, under identifiers.
    assert "registration_number" not in first.facts
    with pytest.raises(InvalidOptions) as refused:
        await call(settings, propublica, operation, query="Example Relief", limit=5)
    assert refused.value.details == {"unknown": ["limit"], "allowed": ["page", "query", "state"]}


async def test_sba_loans(settings: Settings, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sba_loans, "_BLOCK_BYTES", 2_000)
    monkeypatch.setattr(sba_loans, "_ROW_ROOM", 1_600)
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    site = sba.Site()
    site.files[sba.NEW_7A] = sba.as_csv(
        sba.COLUMNS_7A,
        [
            sba.loan_7a("2025-05-05", "Example Bakery LLC"),
            sba.loan_7a("2026-05-05", "Example Bakery LLC", GrossApproval=""),
        ],
    )
    whole, short = await both(
        settings, site, "sba-loans:loans.search", company="Example Bakery", limit=2
    )
    blank, full = whole.data["loans"]
    assert (full["borrower_name"], full["loan_amount"]) == ("Example Bakery LLC", 100000)
    assert (blank["borrower_name"], blank["loan_amount"]) == ("Example Bakery LLC", None)
    unknown, known = short.records
    assert known.facts["recipient_name"] == "Example Bakery LLC"
    assert known.facts["loan_amount"] == known.facts["amount"] == 100000
    assert not {"loan_amount", "amount"} & unknown.facts.keys() and "$" not in unknown.title
    assert short.not_shown is not None and "borrower_name" in short.not_shown.names
