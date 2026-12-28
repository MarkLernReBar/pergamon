"""OSHA inspections before 2016 and case histories, from the API of the US Labor Department.

The API needs a free key. It states no total, so a full page means that more rows may follow. In
December 2026 its copy lacked about a quarter of older inspections and nearly all of the newest, and
its violation table stopped in June 2016. Its history table goes on after that. So the daily files
in ``osha_files`` answer for 2016 and later, and the API adds what they lack.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from datetime import date, timedelta
from typing import cast
from urllib.parse import urlencode

from pydantic import JsonValue

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ProviderNotConfigured, UpstreamError, UpstreamRejected
from pergamon.http import HttpGateway, ensure_success
from pergamon.providers.osha_files import Json
from pergamon.providers.utils import as_list, as_object

HOST = "apiprod.dol.gov"
_API = f"https://{HOST}/v4/get/OSHA/{{table}}/json"
_MOST_VIOLATIONS = 5_000
# The API answers 403 to a longer address, as if the key were wrong.
_LONGEST_QUERY = 1_950
_INSPECTION_FIELDS = (
    "activity_nr estab_name site_address site_city site_state site_zip owner_type safety_hlth "
    "naics_code insp_type insp_scope nr_in_estab open_date close_case_date"
).split()
_VIOLATION_FIELDS = (
    "activity_nr citation_id delete_flag standard viol_type issuance_date abate_date "
    "current_penalty initial_penalty contest_date final_order_date nr_instances nr_exposed"
).split()
_EVENT_FIELDS = (
    "activity_nr citation_id pen_fta hist_event hist_date hist_penalty hist_abate_date hist_vtype"
).split()


def _is(field: str, value: str) -> Json:
    return {"field": field, "operator": "eq", "value": value}


def filters(
    *,
    words: Sequence[str],
    state: str | None,
    city: str | None,
    zip_code: str | None,
    naics: str | None,
    kinds: Sequence[str],
    since: date | None,
    until: date,
) -> Json:
    parts: list[JsonValue] = []
    for word in words:
        # Case counts, and the names are in capitals.
        parts.append({"field": "estab_name", "operator": "like", "value": f"%{word.upper()}%"})
    if state:
        parts.append(_is("site_state", state))
    if city:
        # Some old rows write Chicago and not CHICAGO.
        parts.append({"or": [_is("site_city", form) for form in (city.upper(), city.title())]})
    if zip_code:
        parts.append(_is("site_zip", zip_code))
    if naics:
        parts.append(
            _is("naics_code", naics)
            if len(naics) == 6
            else {"field": "naics_code", "operator": "like", "value": f"{naics}%"}
        )
    if kinds:
        parts.append({"or": [_is("insp_type", code) for code in kinds]})
    # The API has only greater than and less than.
    if since:
        day = since - timedelta(days=1)
        parts.append({"field": "open_date", "operator": "gt", "value": day.isoformat()})
    day = until + timedelta(days=1)
    parts.append({"field": "open_date", "operator": "lt", "value": day.isoformat()})
    return {"and": parts}


class DolApi:
    def __init__(self, settings: Settings, http: HttpGateway, provider: str) -> None:
        self._http = http
        self._key = settings.dol_api_key
        self._provider = provider

    @property
    def ready(self) -> bool:
        return bool(self._key)

    def _configured_key(self) -> str:
        if not self._key:
            raise ProviderNotConfigured(
                "OSHA inspections before 2016 need a free key from the Labor Department. Register "
                "at https://data.dol.gov/registration and set the key in PERGAMON_DOL_API_KEY"
            )
        return self._key

    async def _read(
        self, table: str, fields: list[str], where: Json, limit: int, offset: int, sort_by: str
    ) -> list[Json]:
        params: dict[str, str | int] = {
            "limit": limit,
            "offset": offset,
            "fields": ",".join(fields),
            "sort": "desc",
            "sort_by": sort_by,
            "filter_object": json.dumps(where, separators=(",", ":")),
            # The API reads the key only here. This address never leaves this method.
            "X-API-KEY": self._configured_key(),
        }
        if len(urlencode(params)) > _LONGEST_QUERY:
            raise InvalidOptions(
                "This search is too long for the Labor Department. Use fewer words"
            )
        response = await self._http.get(
            _API.format(table=table),
            params=params,
            allowed_hosts=(HOST,),
            timeout_seconds=60,
        )
        if response.status_code == 204:
            return []
        try:
            ensure_success(response, provider=self._provider)
        except UpstreamRejected as exc:
            if exc.upstream_status in (401, 403):
                raise InvalidOptions(
                    f"The Labor Department answered HTTP {exc.upstream_status} and may have "
                    "refused the key. Check PERGAMON_DOL_API_KEY"
                ) from exc
            raise
        rows = [
            as_object(row)
            for row in as_list(as_object(response.json()).get("data"), context="OSHA rows")
        ]
        if any(not row.keys() >= {"activity_nr", fields[1]} for row in rows):
            raise UpstreamError("The Labor Department changed its OSHA table")
        return rows

    async def _rows_of(self, table: str, numbers: list[str], sort_by: str) -> dict[str, list[Json]]:
        """The rows of one table for these inspections."""
        rows = await self._read(
            table,
            _EVENT_FIELDS if table == "violation_event" else _VIOLATION_FIELDS,
            {"field": "activity_nr", "operator": "in", "value": cast(JsonValue, numbers)},
            _MOST_VIOLATIONS,
            0,
            sort_by,
        )
        if len(rows) >= _MOST_VIOLATIONS:
            raise InvalidOptions("These inspections have too many violations. Use a lower limit")
        found: dict[str, list[Json]] = defaultdict(list)
        for row in rows:
            number = str(row["activity_nr"])
            if number not in numbers:
                raise UpstreamError("The Labor Department did not apply the filters")
            found[number].append(row)
        return found

    async def inspections(
        self, where: Json, *, state: str | None, words: Sequence[str], limit: int, offset: int
    ) -> list[Json]:
        """The newest inspections that fit, from the newest to the oldest."""
        rows = await self._read("inspection", _INSPECTION_FIELDS, where, limit, offset, "open_date")
        for row in rows:
            name = str(row.get("estab_name") or "").upper()
            if (state and row.get("site_state") != state) or any(
                word.upper() not in name for word in words
            ):
                raise UpstreamError("The Labor Department did not apply the filters")
        return rows

    async def inspection(self, number: str) -> Json | None:
        rows = await self._read(
            "inspection", _INSPECTION_FIELDS, _is("activity_nr", number), 2, 0, "open_date"
        )
        if len(rows) > 1 or (rows and str(rows[0]["activity_nr"]) != number):
            raise UpstreamError("The Labor Department did not apply the filters")
        return rows[0] if rows else None

    async def violations(self, numbers: list[str]) -> dict[str, list[Json]]:
        return await self._rows_of("violation", numbers, "issuance_date") if numbers else {}

    async def history(self, numbers: list[str]) -> dict[str, list[Json]]:
        """What happened to each violation, from the oldest step to the newest."""
        found = await self._rows_of("violation_event", numbers, "hist_date") if numbers else {}
        return {
            number: sorted(rows, key=lambda row: str(row.get("hist_date")))
            for number, rows in found.items()
        }
