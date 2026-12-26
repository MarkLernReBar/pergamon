"""Food stores that EPA certified for their refrigeration, from the map of GreenChill.

EPA keeps no public list of the refrigeration system of every store. GreenChill is its voluntary
programme for stores whose systems hold little of the harmful refrigerants or leak little. The map
gives each certified store with its address and level, as of July 2024.
"""

from __future__ import annotations

import re
from collections import Counter
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.banks import US_STATES
from pergamon.contracts import AdapterResult, Page
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Place
from pergamon.providers.bulk_files import Memory

HOST = "services.arcgis.com"
PAGE = "https://www.epa.gov/greenchill/greenchill-certified-stores"
_LAYER = (
    f"https://{HOST}/cJ9YHowT8TU7DUyn/arcgis/rest/services/Certified_GreenChill_Stores"
    "/FeatureServer/0"
)
_LEVELS = ("Platinum", "Gold", "Silver")
_COLUMNS = (
    "Supermarket",
    "StoreNo",
    "StreetAddress",
    "City",
    "State",
    "ZipCode",
    "CertificationLevel",
    "YearsofCertification",
)
_MOST = 2_000


class GreenChillStores(BaseModel, extra="forbid", str_strip_whitespace=True):
    company: str | None = Field(
        default=None, min_length=2, max_length=100, description="Words in the name of the chain."
    )
    city: str | None = Field(default=None, min_length=2, max_length=80)
    state: str | None = Field(
        default=None, min_length=2, max_length=30, description="US state such as Illinois or IL."
    )
    level: Literal["Platinum", "Gold", "Silver"] | None = Field(
        default=None, description="Platinum is the strictest level."
    )
    limit: int = Field(default=50, ge=1, le=1_000)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("state")
    @classmethod
    def _known_state(cls, value: str | None) -> str | None:
        code = US_STATES.get(value.casefold(), value.upper()) if value else None
        if code is not None and code not in US_STATES.values():
            raise ValueError("Use a US state such as Illinois or IL")
        return code


def _words(text: str) -> set[str]:
    return {*re.findall(r"[a-z0-9]+", text.casefold().replace("'", "").replace("\u2019", ""))}


def _store(row: Any) -> dict[str, JsonValue]:
    held = row.get("attributes") if isinstance(row, dict) else None
    if not isinstance(held, dict) or not {*_COLUMNS} <= {*held}:
        raise UpstreamError("EPA changed the columns of its GreenChill stores")
    text = {name: " ".join(str(held[name] or "").split()) for name in _COLUMNS}
    years = held["YearsofCertification"]
    return {
        "company": text["Supermarket"],
        "store_number": text["StoreNo"] or None,
        "street": text["StreetAddress"],
        "city": text["City"],
        "state": text["State"].upper(),
        "zip": text["ZipCode"],
        "level": text["CertificationLevel"],
        "years_certified": years if isinstance(years, int) else None,
    }


def _place(one: dict[str, JsonValue]) -> Place:
    address = ", ".join(str(one[part]) for part in ("street", "city", "state", "zip") if one[part])
    return Place(
        id=f"epa-facilities:greenchill:{one['company']}:{one['store_number'] or address}",
        provider="epa-facilities",
        title=f"{one['company']}, {address}",
        name=str(one["company"]),
        address=address,
        place_type="food store",
        url=PAGE,
        attributes=one,
    )


class GreenChill:
    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        self._memory = Memory()

    async def _ask(self, path: str, params: dict[str, str | int]) -> dict[str, Any]:
        result = await self._http.get(
            f"{_LAYER}{path}", allowed_hosts=(HOST,), params={**params, "f": "json"}
        )
        ensure_success(result, provider="EPA GreenChill")
        data = result.json()
        # The server reports an error with HTTP 200.
        if not isinstance(data, dict) or "error" in data:
            raise UpstreamError("EPA GreenChill did not send its stores")
        return data

    async def _read(self) -> tuple[list[dict[str, JsonValue]], str]:
        async def build() -> tuple[list[dict[str, JsonValue]], str]:
            about = await self._ask("", {})
            edited = (about.get("editingInfo") or {}).get("dataLastEditDate")
            found = await self._ask(
                "/query",
                {
                    "where": "1=1",
                    "outFields": ",".join(_COLUMNS),
                    "returnGeometry": "false",
                    "orderByFields": "ObjectId",
                    "resultRecordCount": _MOST,
                },
            )
            rows = found.get("features")
            if not isinstance(edited, int) or not isinstance(rows, list) or not rows:
                raise UpstreamError("EPA GreenChill did not send its stores")
            if found.get("exceededTransferLimit"):
                raise UpstreamError("EPA GreenChill has more stores than one answer holds")
            day = datetime.fromtimestamp(edited / 1000, UTC).date().isoformat()
            return [_store(row) for row in rows], day

        return await self._memory.remember("stores", build)

    async def search(self, asked: GreenChillStores) -> AdapterResult:
        stores, day = await self._read()
        company, city = _words(asked.company or ""), (asked.city or "").casefold()
        found = [
            one
            for one in stores
            if asked.state in (None, one["state"])
            and asked.level in (None, one["level"])
            and city in ("", str(one["city"]).casefold())
            and company <= _words(str(one["company"]))
        ]
        found.sort(key=lambda one: (str(one["company"]), str(one["state"]), str(one["city"])))
        shown = found[asked.offset : asked.offset + asked.limit]
        end = asked.offset + len(shown)
        chains: list[JsonValue] = [
            {"company": name, "certified_stores": number}
            for name, number in Counter(str(one["company"]) for one in found).most_common(50)
        ]
        return AdapterResult(
            data={
                "stores": [*shown],
                "count": len(shown),
                "total": len(found),
                "companies": chains,
                "as_of": day,
                "note": (
                    f"EPA's GreenChill list as of {day}, the newest one posted. Certification is "
                    "voluntary, so a store that is not here can have any refrigeration system. "
                    "The list does not name the refrigerant or the maker of the system. Platinum, "
                    "Gold and Silver need a low charge and low leaks of harmful refrigerants, and "
                    "Platinum is the strictest. EPA publishes no list of other stores by system."
                ),
            },
            source_urls=[PAGE, _LAYER],
            page=Page(total=len(found), next_cursor=str(end) if end < len(found) else None),
            primitives=[_place(one) for one in shown],
            license="US government work, public domain",
            attribution="US Environmental Protection Agency, GreenChill",
        )
