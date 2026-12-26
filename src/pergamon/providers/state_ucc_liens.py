"""Multi-state Uniform Commercial Code (UCC) lien filings from official open-data Socrata APIs.

Queries live, zero-key official state and municipal UCC filing portals:

- **Colorado** (`data.colorado.gov`, Secretary of State): joins UCC Debtors (`8upq-58vz`),
  Secured Parties (`ap62-sav4`), Filing Information (`wffy-3uut`), and Collateral (`4am6-w6u4`)
  on `fileid`.
- **Oregon** (`data.oregon.gov`, Secretary of State): reads recent UCC Filings (`snfi-f79b`,
  both debtors and secured parties) and the active UCC Secured Parties list (`2kf7-i54h`).
- **Connecticut** (`data.ct.gov`, Secretary of State): reads UCC Lien Filings (`xfev-8smz`).
- **New York City** (`data.cityofnewyork.us`, Dept. of Finance ACRIS): joins Personal Property
  Parties (`nbbg-wtuz`) with Personal Property Master (`sv7x-dduq`) on `document_id`.

All filtering runs server-side via SoQL `$where` queries. Personal email fields are never
requested or returned.
"""

from __future__ import annotations

import asyncio
import re
from collections import defaultdict
from datetime import date
from typing import Literal, cast

from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Filing, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

CO_HOST = "data.colorado.gov"
OR_HOST = "data.oregon.gov"
CT_HOST = "data.ct.gov"
NY_HOST = "data.cityofnewyork.us"
_ALLOWED_HOSTS = (CO_HOST, OR_HOST, CT_HOST, NY_HOST)

_CO_FILINGS = "wffy-3uut"
_CO_DEBTORS = "8upq-58vz"
_CO_SECURED = "ap62-sav4"
_CO_COLLATERAL = "4am6-w6u4"
_OR_FILINGS = "snfi-f79b"
_OR_SECURED = "2kf7-i54h"
_CT_LIENS = "xfev-8smz"
_NY_MASTER = "sv7x-dduq"
_NY_PARTIES = "nbbg-wtuz"

_TIMEOUT_SECONDS = 30.0
_HOMEPAGE = "https://data.colorado.gov/d/wffy-3uut"

UccState = Literal["CO", "OR", "CT", "NY"]
_STATE_ALIASES: dict[str, UccState] = {
    "CO": "CO",
    "COLORADO": "CO",
    "OR": "OR",
    "OREGON": "OR",
    "CT": "CT",
    "CONNECTICUT": "CT",
    "NY": "NY",
    "NYC": "NY",
    "NEW YORK": "NY",
    "NEW YORK CITY": "NY",
}
_ALL_STATES: tuple[UccState, ...] = ("CO", "OR", "CT", "NY")


def _clean(value: object) -> str | None:
    if value is None:
        return None
    text = " ".join(str(value).split())
    return text or None


def _iso_date(value: object) -> str | None:
    text = _clean(value)
    if not text:
        return None
    if re.match(r"^\d{4}-\d{2}-\d{2}", text):
        day = text[:10]
        return None if day in ("0001-01-01", "9999-12-31") else day
    return text


def _soql_quote(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _soql_like_words(column: str, text: str) -> str:
    words = [w for w in re.findall(r"[A-Za-z0-9]+", text.upper()) if len(w) >= 2][:4]
    if not words:
        words = [text.upper().strip()]
    return " AND ".join(
        f"upper({column}) LIKE {_soql_quote('%' + word + '%')}" for word in words if word
    )


def _join_address(*parts: object) -> str | None:
    skip = ("USA", "UNITED STATES", "US")
    cleaned = [p for raw in parts if (p := _clean(raw)) and p.upper() not in skip]
    return ", ".join(cleaned) or None


class StateUccSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    state: UccState | None = Field(
        default=None,
        description=(
            "State to search: CO (Colorado), OR (Oregon), CT (Connecticut), or NY (New York "
            "City ACRIS). Leave blank to search across all four covered registers."
        ),
    )
    debtor: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Debtor (borrower) company or organization name keywords.",
    )
    secured_party: str | None = Field(
        default=None,
        min_length=2,
        max_length=120,
        description="Secured party (lender, lessor, or bank) name keywords, e.g. 'Kubota Credit'.",
    )
    city: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Optional city of the debtor or secured party.",
    )
    file_number: str | None = Field(
        default=None,
        min_length=3,
        max_length=40,
        description="Optional UCC filing number, master document ID, or ACRIS document ID.",
    )
    filed_from: date | None = Field(
        default=None,
        description="Keep filings accepted/recorded on or after this date (YYYY-MM-DD).",
    )
    filed_to: date | None = Field(
        default=None,
        description="Keep filings accepted/recorded on or before this date (YYYY-MM-DD).",
    )
    limit: int = Field(
        default=20,
        ge=1,
        le=100,
        description="Maximum UCC filings to return.",
    )
    offset: int = Field(
        default=0,
        ge=0,
        le=10_000,
        description="Filings to skip for paging.",
    )

    @field_validator("state", mode="before")
    @classmethod
    def _normalize_state(cls, value: object) -> object:
        if value is None:
            return None
        if isinstance(value, str):
            key = " ".join(value.strip().upper().split())
            if key in _STATE_ALIASES:
                return _STATE_ALIASES[key]
        return value

    @model_validator(mode="after")
    def _validate_query(self) -> StateUccSearchInput:
        if self.filed_from and self.filed_to and self.filed_from > self.filed_to:
            raise ValueError("filed_from cannot be after filed_to")
        if not any((self.debtor, self.secured_party, self.file_number, self.city, self.filed_from)):
            raise ValueError(
                "Provide at least one filter: debtor, secured_party, file_number, city, "
                "or filed_from"
            )
        return self


class StateUccLiensAdapter(SourceAdapter):
    provider_id = "state-ucc-liens"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State UCC Lien Filings (CO, OR, CT, NYC)",
            description=(
                "Search Uniform Commercial Code (UCC) financing statements, equipment liens, "
                "debtors, secured parties, and collateral descriptions across official zero-key "
                "open-data portals in Colorado, Oregon, Connecticut, and New York City (ACRIS)."
            ),
            homepage=_HOMEPAGE,
            license=(
                "Public records of the Colorado, Oregon, and Connecticut Secretaries of State "
                "and the New York City Department of Finance."
            ),
            attribution=(
                "Colorado Secretary of State; Oregon Secretary of State; Connecticut Secretary "
                "of the State; NYC Department of Finance (ACRIS)"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="filings.search",
                    summary=(
                        "Search UCC lien filings by debtor, secured party (lender), state "
                        "(CO, OR, CT, NY), city, filing number, or date range."
                    ),
                    input_model=StateUccSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"filings.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "filings.search" and isinstance(options, StateUccSearchInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _socrata(
        self,
        host: str,
        dataset_id: str,
        *,
        where: str | None = None,
        order: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> tuple[list[dict[str, JsonValue]], str]:
        url = f"https://{host}/resource/{dataset_id}.json"
        params: dict[str, str | int | float | bool | None] = {"$limit": limit, "$offset": offset}
        if where:
            params["$where"] = where
        if order:
            params["$order"] = order
        result = await self._http.get(
            url,
            allowed_hosts=_ALLOWED_HOSTS,
            params=params,
            timeout_seconds=_TIMEOUT_SECONDS,
        )
        ensure_success(result, provider=self.provider_id)
        payload = result.json()
        if not isinstance(payload, list):
            raise UpstreamError(
                f"{host}/{dataset_id} did not return a JSON list of Socrata records",
                upstream_status=result.status_code,
            )
        rows = [as_object(item, context=f"{host}/{dataset_id} row") for item in as_list(payload)]
        return rows, result.url

    async def _search_colorado(
        self, options: StateUccSearchInput, fetch_limit: int
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        urls: list[str] = []
        file_ids: list[str] = []
        debtors_by_file: dict[str, list[dict[str, JsonValue]]] = defaultdict(list)
        secured_by_file: dict[str, list[dict[str, JsonValue]]] = defaultdict(list)
        filings_by_file: dict[str, dict[str, JsonValue]] = {}
        collateral_by_file: dict[str, list[str]] = defaultdict(list)

        if options.file_number:
            clauses = [
                f"(transactionid = {_soql_quote(options.file_number)} OR "
                f"masterdocumentid = {_soql_quote(options.file_number)} OR "
                f"fileid = {_soql_quote(options.file_number)})"
            ]
            rows, url = await self._socrata(
                CO_HOST, _CO_FILINGS, where=" AND ".join(clauses), limit=fetch_limit
            )
            urls.append(url)
            for row in rows:
                fid = _clean(row.get("fileid"))
                if fid:
                    filings_by_file[fid] = row
                    file_ids.append(fid)
        elif options.debtor:
            clauses = [
                "recordstatus = 'active'",
                _soql_like_words("organizationname", options.debtor),
            ]
            if options.city:
                clauses.append(f"upper(city) = {_soql_quote(options.city.upper())}")
            rows, url = await self._socrata(
                CO_HOST, _CO_DEBTORS, where=" AND ".join(clauses), limit=fetch_limit
            )
            urls.append(url)
            for row in rows:
                fid = _clean(row.get("fileid"))
                if fid:
                    debtors_by_file[fid].append(row)
                    file_ids.append(fid)
        elif options.secured_party:
            clauses = [
                "recordstatus = 'active'",
                _soql_like_words("organizationname", options.secured_party),
            ]
            if options.city:
                clauses.append(f"upper(city) = {_soql_quote(options.city.upper())}")
            rows, url = await self._socrata(
                CO_HOST, _CO_SECURED, where=" AND ".join(clauses), limit=fetch_limit
            )
            urls.append(url)
            for row in rows:
                fid = _clean(row.get("fileid"))
                if fid:
                    secured_by_file[fid].append(row)
                    file_ids.append(fid)
        else:
            clauses = []
            if options.filed_from:
                clauses.append(f"filingdate >= {_soql_quote(options.filed_from.isoformat())}")
            if options.filed_to:
                clauses.append(f"filingdate <= {_soql_quote(options.filed_to.isoformat())}")
            if options.city:
                city_q = _soql_quote(options.city.upper())
                d_rows, url = await self._socrata(
                    CO_HOST,
                    _CO_DEBTORS,
                    where=(
                        f"recordstatus = 'active' AND upper(city) = {city_q} "
                        "AND organizationname IS NOT NULL"
                    ),
                    limit=fetch_limit,
                )
                urls.append(url)
                for row in d_rows:
                    fid = _clean(row.get("fileid"))
                    if fid:
                        debtors_by_file[fid].append(row)
                        file_ids.append(fid)
            else:
                rows, url = await self._socrata(
                    CO_HOST,
                    _CO_FILINGS,
                    where=" AND ".join(clauses) or None,
                    order="filingdate DESC",
                    limit=fetch_limit,
                )
                urls.append(url)
                for row in rows:
                    fid = _clean(row.get("fileid"))
                    if fid:
                        filings_by_file[fid] = row
                        file_ids.append(fid)

        unique_ids = list(dict.fromkeys(file_ids))[:40]
        if not unique_ids:
            return [], urls

        id_list = ", ".join(_soql_quote(fid) for fid in unique_ids)
        tasks = []
        need_filings = not filings_by_file
        need_debtors = not debtors_by_file
        need_secured = not secured_by_file
        if need_filings:
            tasks.append(
                (
                    "filings",
                    self._socrata(
                        CO_HOST, _CO_FILINGS, where=f"fileid in ({id_list})", limit=100
                    ),
                )
            )
        if need_debtors:
            tasks.append(
                (
                    "debtors",
                    self._socrata(
                        CO_HOST,
                        _CO_DEBTORS,
                        where=f"fileid in ({id_list}) AND recordstatus = 'active'",
                        limit=100,
                    ),
                )
            )
        if need_secured:
            tasks.append(
                (
                    "secured",
                    self._socrata(
                        CO_HOST,
                        _CO_SECURED,
                        where=f"fileid in ({id_list}) AND recordstatus = 'active'",
                        limit=100,
                    ),
                )
            )
        tasks.append(
            (
                "collateral",
                self._socrata(
                    CO_HOST,
                    _CO_COLLATERAL,
                    where=f"fileid in ({id_list}) AND recordstatus = 'active'",
                    limit=100,
                ),
            )
        )

        fetched = await asyncio.gather(*(coro for _, coro in tasks))
        for (kind, _), (rows, url) in zip(tasks, fetched, strict=True):
            urls.append(url)
            for row in rows:
                fid = _clean(row.get("fileid"))
                if not fid:
                    continue
                if kind == "filings":
                    filings_by_file.setdefault(fid, row)
                elif kind == "debtors":
                    debtors_by_file[fid].append(row)
                elif kind == "secured":
                    secured_by_file[fid].append(row)
                elif kind == "collateral":
                    desc = _clean(row.get("collateraldescription"))
                    extra = _clean(row.get("additionalcollateraldescription"))
                    combined = " — ".join(
                        part for part in (desc, extra) if part and part.upper() != "UNKNOWN"
                    )
                    if combined:
                        collateral_by_file[fid].append(combined)

        out: list[dict[str, JsonValue]] = []
        for fid in unique_ids:
            filing = filings_by_file.get(fid, {})
            filed_date = _iso_date(filing.get("filingdate"))
            if options.filed_from and filed_date and filed_date < options.filed_from.isoformat():
                continue
            if options.filed_to and filed_date and filed_date > options.filed_to.isoformat():
                continue

            d_rows = debtors_by_file.get(fid, [])
            s_rows = secured_by_file.get(fid, [])
            debtor_names = [
                n for r in d_rows if (n := _clean(r.get("organizationname")))
            ]
            secured_names = [
                n
                for r in s_rows
                if (
                    n := _clean(r.get("organizationname"))
                    or _clean(f"{r.get('firstname') or ''} {r.get('lastname') or ''}")
                )
            ]
            if options.debtor and not any(
                options.debtor.casefold() in name.casefold() for name in debtor_names
            ):
                words = re.findall(r"[a-z0-9]+", options.debtor.casefold())
                if not any(all(w in name.casefold() for w in words) for name in debtor_names):
                    continue
            if options.secured_party:
                sp_words = re.findall(r"[a-z0-9]+", options.secured_party.casefold())
                if not any(all(w in name.casefold() for w in sp_words) for name in secured_names):
                    continue

            first_d = d_rows[0] if d_rows else {}
            tx_id = (
                _clean(filing.get("transactionid"))
                or _clean(filing.get("masterdocumentid"))
                or fid
            )
            doc_type = _clean(filing.get("documenttype")) or _clean(filing.get("filingtype"))
            record: dict[str, JsonValue] = {
                "state": "CO",
                "jurisdiction": "Colorado Secretary of State",
                "filing_number": tx_id,
                "master_document_id": _clean(filing.get("masterdocumentid")),
                "file_id": fid,
                "filing_type": doc_type,
                "transaction_type": _clean(filing.get("transactiontype")),
                "filed_date": filed_date,
                "terminated": filing.get("terminationflag")
                if isinstance(filing.get("terminationflag"), bool)
                else None,
                "debtor": debtor_names[0] if debtor_names else None,
                "debtors": cast(JsonValue, debtor_names) if debtor_names else None,
                "debtor_city": _clean(first_d.get("city")),
                "debtor_state": _clean(first_d.get("state")),
                "debtor_address": _join_address(
                    first_d.get("address1"),
                    first_d.get("city"),
                    first_d.get("state"),
                    first_d.get("zipcode"),
                ),
                "secured_party": secured_names[0] if secured_names else None,
                "secured_parties": cast(JsonValue, secured_names) if secured_names else None,
                "collateral": collateral_by_file[fid][0] if collateral_by_file.get(fid) else None,
                "record_url": f"https://{CO_HOST}/d/{_CO_FILINGS}",
            }
            out.append({k: v for k, v in record.items() if v is not None})
        return out, urls

    async def _search_oregon(
        self, options: StateUccSearchInput, fetch_limit: int
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        urls: list[str] = []
        # Recent monthly filings table has both DB (debtor) and SP (secured party).
        # Full active secured-party table (`2kf7-i54h`) has historical active SP rows.
        out: list[dict[str, JsonValue]] = []

        if options.secured_party and not options.debtor:
            clauses = [_soql_like_words("secured_party", options.secured_party)]
            if options.city:
                clauses.append(f"upper(city) = {_soql_quote(options.city.upper())}")
            if options.file_number:
                clauses.append(f"filenumber = {_soql_quote(options.file_number)}")
            if options.filed_from:
                clauses.append(f"filing_date >= {_soql_quote(options.filed_from.isoformat())}")
            if options.filed_to:
                clauses.append(f"filing_date <= {_soql_quote(options.filed_to.isoformat())}")
            rows, url = await self._socrata(
                OR_HOST,
                _OR_SECURED,
                where=" AND ".join(clauses),
                order="filing_date DESC",
                limit=fetch_limit,
            )
            urls.append(url)
            for row in rows:
                img = row.get("image_link")
                img_url = _clean(img.get("url")) if isinstance(img, dict) else _clean(img)
                record: dict[str, JsonValue] = {
                    "state": "OR",
                    "jurisdiction": "Oregon Secretary of State",
                    "filing_number": _clean(row.get("filenumber")),
                    "filing_type": _clean(row.get("lt_cd")),
                    "filed_date": _iso_date(row.get("filing_date")),
                    "secured_party": _clean(row.get("secured_party")),
                    "secured_party_city": _clean(row.get("city")),
                    "secured_party_state": _clean(row.get("state")),
                    "record_url": img_url or f"https://{OR_HOST}/d/{_OR_SECURED}",
                }
                out.append({k: v for k, v in record.items() if v is not None})
            return out, urls

        clauses = []
        if options.debtor:
            clauses.append("party_type = 'DB'")
            clauses.append("entity_type = 'ORG'")
            clauses.append(_soql_like_words("entity", options.debtor))
        elif options.file_number:
            clauses.append(
                f"(file_number = {_soql_quote(options.file_number)} OR "
                f"original_file_number = {_soql_quote(options.file_number)})"
            )
        else:
            clauses.append("entity_type = 'ORG'")
        if options.city:
            clauses.append(f"upper(city_descr) = {_soql_quote(options.city.upper())}")
        if options.filed_from:
            clauses.append(f"filing_date >= {_soql_quote(options.filed_from.isoformat())}")
        if options.filed_to:
            clauses.append(f"filing_date <= {_soql_quote(options.filed_to.isoformat())}")

        rows, url = await self._socrata(
            OR_HOST,
            _OR_FILINGS,
            where=" AND ".join(clauses),
            order="filing_date DESC",
            limit=fetch_limit,
        )
        urls.append(url)
        file_nums = list(
            dict.fromkeys(
                fn for r in rows if (fn := _clean(r.get("file_number")))
            )
        )[:40]
        if not file_nums:
            return [], urls

        fn_in = ", ".join(_soql_quote(fn) for fn in file_nums)
        peers, peer_url = await self._socrata(
            OR_HOST, _OR_FILINGS, where=f"file_number in ({fn_in})", limit=200
        )
        urls.append(peer_url)

        grouped: dict[str, list[dict[str, JsonValue]]] = defaultdict(list)
        for peer in peers:
            fn = _clean(peer.get("file_number"))
            if fn:
                grouped[fn].append(peer)

        for fn in file_nums:
            group = grouped.get(fn, [])
            if not group:
                continue
            first = group[0]
            debtors = [
                n
                for r in group
                if _clean(r.get("party_type")) == "DB"
                and _clean(r.get("entity_type")) == "ORG"
                and (n := _clean(r.get("entity")))
            ]
            secured = [
                n
                for r in group
                if _clean(r.get("party_type")) == "SP" and (n := _clean(r.get("entity")))
            ]
            if options.secured_party:
                sp_words = re.findall(r"[a-z0-9]+", options.secured_party.casefold())
                if not any(all(w in name.casefold() for w in sp_words) for name in secured):
                    continue
            db_row = next((r for r in group if _clean(r.get("party_type")) == "DB"), first)
            img = first.get("image_link")
            img_url = _clean(img.get("url")) if isinstance(img, dict) else _clean(img)
            record = {
                "state": "OR",
                "jurisdiction": "Oregon Secretary of State",
                "filing_number": fn,
                "original_file_number": _clean(first.get("original_file_number")),
                "filing_type": _clean(first.get("lien_type")),
                "transaction_type": _clean(first.get("file_type")),
                "filed_date": _iso_date(first.get("filing_date")),
                "lapse_date": _iso_date(first.get("lapse_date")),
                "debtor": debtors[0] if debtors else None,
                "debtors": cast(JsonValue, debtors) if debtors else None,
                "debtor_city": _clean(db_row.get("city_descr")),
                "debtor_state": _clean(db_row.get("st_cd_txt")),
                "secured_party": secured[0] if secured else None,
                "secured_parties": cast(JsonValue, secured) if secured else None,
                "record_url": img_url or f"https://{OR_HOST}/d/{_OR_FILINGS}",
            }
            out.append({k: v for k, v in record.items() if v is not None})
        return out, urls

    async def _search_connecticut(
        self, options: StateUccSearchInput, fetch_limit: int
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        clauses = ["debtor_nm_bus IS NOT NULL"]
        if options.debtor:
            clauses.append(_soql_like_words("debtor_nm_bus", options.debtor))
        if options.secured_party:
            clauses.append(_soql_like_words("sec_party_nm_bus", options.secured_party))
        if options.city:
            clauses.append(f"upper(debtor_ad_city) = {_soql_quote(options.city.upper())}")
        if options.file_number:
            clauses.append(
                f"(id_lien_flng_nbr = {_soql_quote(options.file_number)} OR "
                f"id_ucc_flng_nbr = {_soql_quote(options.file_number)})"
            )
        if options.filed_from:
            clauses.append(f"dt_accept >= {_soql_quote(options.filed_from.isoformat())}")
        if options.filed_to:
            clauses.append(f"dt_accept <= {_soql_quote(options.filed_to.isoformat())}")

        rows, url = await self._socrata(
            CT_HOST,
            _CT_LIENS,
            where=" AND ".join(clauses),
            order="dt_accept DESC",
            limit=fetch_limit,
        )
        out: list[dict[str, JsonValue]] = []
        for row in rows:
            fnum = _clean(row.get("id_lien_flng_nbr")) or _clean(row.get("id_ucc_flng_nbr"))
            record: dict[str, JsonValue] = {
                "state": "CT",
                "jurisdiction": "Connecticut Secretary of the State",
                "filing_number": fnum,
                "filing_type": _clean(row.get("tx_lien_descript"))
                or _clean(row.get("cd_flng_type")),
                "transaction_type": _clean(row.get("cd_flng_type")),
                "status": _clean(row.get("lien_status")),
                "filed_date": _iso_date(row.get("dt_accept")),
                "lapse_date": _iso_date(row.get("dt_lapse")),
                "debtor": _clean(row.get("debtor_nm_bus")),
                "debtor_city": _clean(row.get("debtor_ad_city")),
                "debtor_state": _clean(row.get("debtor_ad_state")),
                "secured_party": _clean(row.get("sec_party_nm_bus")),
                "record_url": f"https://{CT_HOST}/d/{_CT_LIENS}",
            }
            out.append({k: v for k, v in record.items() if v is not None})
        return out, [url]

    async def _search_nyc(
        self, options: StateUccSearchInput, fetch_limit: int
    ) -> tuple[list[dict[str, JsonValue]], list[str]]:
        urls: list[str] = []
        doc_ids: list[str] = []
        parties_by_doc: dict[str, list[dict[str, JsonValue]]] = defaultdict(list)
        masters_by_doc: dict[str, dict[str, JsonValue]] = {}

        if options.file_number:
            rows, url = await self._socrata(
                NY_HOST,
                _NY_MASTER,
                where=(
                    f"document_id = {_soql_quote(options.file_number)} OR "
                    f"crfn = {_soql_quote(options.file_number)}"
                ),
                limit=fetch_limit,
            )
            urls.append(url)
            for row in rows:
                did = _clean(row.get("document_id"))
                if did:
                    masters_by_doc[did] = row
                    doc_ids.append(did)
        elif options.debtor:
            clauses = ["party_type = '1'", _soql_like_words("name", options.debtor)]
            if options.city:
                clauses.append(f"upper(city) = {_soql_quote(options.city.upper())}")
            rows, url = await self._socrata(
                NY_HOST, _NY_PARTIES, where=" AND ".join(clauses), limit=fetch_limit
            )
            urls.append(url)
            for row in rows:
                did = _clean(row.get("document_id"))
                if did:
                    parties_by_doc[did].append(row)
                    doc_ids.append(did)
        elif options.secured_party:
            clauses = ["party_type = '2'", _soql_like_words("name", options.secured_party)]
            if options.city:
                clauses.append(f"upper(city) = {_soql_quote(options.city.upper())}")
            rows, url = await self._socrata(
                NY_HOST, _NY_PARTIES, where=" AND ".join(clauses), limit=fetch_limit
            )
            urls.append(url)
            for row in rows:
                did = _clean(row.get("document_id"))
                if did:
                    parties_by_doc[did].append(row)
                    doc_ids.append(did)
        else:
            clauses = []
            if options.filed_from:
                start_q = _soql_quote(options.filed_from.isoformat())
                clauses.append(f"recorded_datetime >= {start_q}")
            if options.filed_to:
                clauses.append(f"recorded_datetime <= {_soql_quote(options.filed_to.isoformat())}")
            rows, url = await self._socrata(
                NY_HOST,
                _NY_MASTER,
                where=" AND ".join(clauses) or None,
                order="recorded_datetime DESC",
                limit=fetch_limit,
            )
            urls.append(url)
            for row in rows:
                did = _clean(row.get("document_id"))
                if did:
                    masters_by_doc[did] = row
                    doc_ids.append(did)

        unique_ids = list(dict.fromkeys(doc_ids))[:40]
        if not unique_ids:
            return [], urls

        id_in = ", ".join(_soql_quote(did) for did in unique_ids)
        tasks = []
        if not masters_by_doc:
            tasks.append(
                (
                    "master",
                    self._socrata(
                        NY_HOST, _NY_MASTER, where=f"document_id in ({id_in})", limit=100
                    ),
                )
            )
        tasks.append(
            (
                "parties",
                self._socrata(
                    NY_HOST, _NY_PARTIES, where=f"document_id in ({id_in})", limit=200
                ),
            )
        )
        fetched = await asyncio.gather(*(coro for _, coro in tasks))
        for (kind, _), (rows, url) in zip(tasks, fetched, strict=True):
            urls.append(url)
            for row in rows:
                did = _clean(row.get("document_id"))
                if not did:
                    continue
                if kind == "master":
                    masters_by_doc.setdefault(did, row)
                else:
                    parties_by_doc[did].append(row)

        out: list[dict[str, JsonValue]] = []
        for did in unique_ids:
            master = masters_by_doc.get(did, {})
            filed_date = _iso_date(master.get("recorded_datetime"))
            if options.filed_from and filed_date and filed_date < options.filed_from.isoformat():
                continue
            if options.filed_to and filed_date and filed_date > options.filed_to.isoformat():
                continue
            p_rows = parties_by_doc.get(did, [])
            debtors = list(
                dict.fromkeys(
                    n
                    for r in p_rows
                    if _clean(r.get("party_type")) == "1" and (n := _clean(r.get("name")))
                )
            )
            secured = list(
                dict.fromkeys(
                    n
                    for r in p_rows
                    if _clean(r.get("party_type")) == "2" and (n := _clean(r.get("name")))
                )
            )
            if options.debtor:
                d_words = re.findall(r"[a-z0-9]+", options.debtor.casefold())
                if not any(all(w in name.casefold() for w in d_words) for name in debtors):
                    continue
            if options.secured_party:
                sp_words = re.findall(r"[a-z0-9]+", options.secured_party.casefold())
                if not any(all(w in name.casefold() for w in sp_words) for name in secured):
                    continue
            first_d = next((r for r in p_rows if _clean(r.get("party_type")) == "1"), {})
            record: dict[str, JsonValue] = {
                "state": "NY",
                "jurisdiction": "NYC Department of Finance (ACRIS Personal Property)",
                "filing_number": _clean(master.get("crfn")) or did,
                "document_id": did,
                "filing_type": _clean(master.get("doc_type")),
                "ucc_collateral_code": _clean(master.get("ucc_collateral")),
                "filed_date": filed_date,
                "debtor": debtors[0] if debtors else None,
                "debtors": cast(JsonValue, debtors) if debtors else None,
                "debtor_city": _clean(first_d.get("city")),
                "debtor_state": _clean(first_d.get("state")),
                "secured_party": secured[0] if secured else None,
                "secured_parties": cast(JsonValue, secured) if secured else None,
                "record_url": f"https://{NY_HOST}/d/{_NY_MASTER}",
            }
            out.append({k: v for k, v in record.items() if v is not None})
        return out, urls

    async def _search(self, options: StateUccSearchInput) -> AdapterResult:
        target_states: tuple[UccState, ...] = (options.state,) if options.state else _ALL_STATES
        cap = 100 if len(target_states) == 1 else 30
        per_state_limit = min(cap, options.offset + options.limit)

        dispatch = {
            "CO": self._search_colorado,
            "OR": self._search_oregon,
            "CT": self._search_connecticut,
            "NY": self._search_nyc,
        }
        results = await asyncio.gather(
            *(dispatch[state](options, per_state_limit) for state in target_states),
            return_exceptions=len(target_states) > 1,
        )

        all_filings: list[dict[str, JsonValue]] = []
        source_urls: list[str] = []
        state_errors: dict[str, str] = {}
        first_error: Exception | None = None

        for state, outcome in zip(target_states, results, strict=True):
            if isinstance(outcome, BaseException):
                if isinstance(outcome, Exception):
                    first_error = first_error or outcome
                    state_errors[state] = str(outcome)
                continue
            rows, urls = outcome
            all_filings.extend(rows)
            source_urls.extend(urls)

        if len(state_errors) == len(target_states) and first_error is not None:
            raise first_error

        all_filings.sort(
            key=lambda item: (
                str(item.get("filed_date") or ""),
                str(item.get("filing_number") or ""),
            ),
            reverse=True,
        )
        total = len(all_filings)
        window = all_filings[options.offset : options.offset + options.limit]
        end = options.offset + len(window)

        primitives: list[Primitive] = []
        for idx, row in enumerate(window, options.offset + 1):
            st = str(row.get("state") or "US")
            fnum = str(row.get("filing_number") or idx)
            debtor = str(row.get("debtor") or "Unknown debtor")
            sp = str(row.get("secured_party") or "Secured party not listed")
            title = f"UCC {st} {fnum}: {debtor}"
            primitives.append(
                Filing(
                    id=f"{self.provider_id}:{st}:{fnum}:{idx}",
                    provider=self.provider_id,
                    title=title,
                    filing_type=str(row.get("filing_type") or "UCC"),
                    entity_name=debtor,
                    filed_at=str(row.get("filed_date")) if row.get("filed_date") else None,
                    url=str(row.get("record_url") or _HOMEPAGE),
                    summary=f"{st} UCC filing {fnum} on {debtor} by {sp}.",
                    identifiers={"ucc_filing_number": fnum},
                    attributes=row,
                )
            )

        data: dict[str, JsonValue] = {
            "states_queried": list(target_states),
            "filings": cast(JsonValue, window),
            "count": len(window),
            "total": total,
            "note": (
                "Reads official open-data UCC portals for Colorado (daily), Oregon (recent "
                "monthly filings plus active secured parties), Connecticut (daily), and New York "
                "City (ACRIS personal property). Other states do not publish free zero-key bulk "
                "UCC APIs."
            ),
        }
        if state_errors:
            data["state_errors"] = cast(JsonValue, state_errors)

        return AdapterResult(
            data=data,
            source_urls=list(dict.fromkeys(source_urls)),
            page=Page(next_cursor=str(end) if end < total else None, total=total),
            primitives=primitives,
            license=(
                "Public records of the Colorado, Oregon, and Connecticut Secretaries of State "
                "and the New York City Department of Finance."
            ),
            attribution=(
                "Colorado Secretary of State; Oregon Secretary of State; Connecticut Secretary "
                "of the State; NYC Department of Finance (ACRIS)"
            ),
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [StateUccLiensAdapter(http)]
