"""Typed adapters for high-value public sources that have no official API.

The layer covers three acquisition patterns: fixed-host HTML form portals,
undocumented XHR/ArcGIS endpoints used by public search pages, and bounded bulk
CSV snapshots. Every adapter keeps the original source URL and emits shared
primitives with the raw evidence attached.
"""

from __future__ import annotations

import json
import re
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from html import unescape
from importlib.resources import files
from typing import Any, Literal, cast
from urllib.parse import urljoin

from pydantic import BaseModel, Field, JsonValue, model_validator

from pergamon.company_names import CANDIDATE_NOTE, MATCHES, WantedName, bare_name, spellings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success, note_held
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Entity, Event, Organization, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.snapshots import load_csv_snapshot
from pergamon.providers.utils import as_object, optional_int

_TDLR = "https://www.tdlr.texas.gov/LicenseSearch/"


def _detail_url(href: str) -> str | None:
    return urljoin(_TDLR, href) if href else None


def _clean(value: str) -> str:
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", value))).strip()


def _visible_text(html: str) -> str:
    without_scripts = re.sub(r"<(script|style)\b.*?</\1>", " ", html, flags=re.S | re.I)
    return _clean(without_scripts)


def _labeled(text: str, start: str, end: str | None) -> str:
    if end is None:
        pattern = re.compile(re.escape(start) + r"\s*(.*)$", re.S)
    else:
        pattern = re.compile(re.escape(start) + r"\s*(.*?)\s*" + re.escape(end), re.S)
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def _unread(source: str, missing: str) -> UpstreamError:
    return UpstreamError(
        f"The {source} answer could not be read, so it is not evidence that {missing}"
    )


async def _by_spelling(
    name: str, ask: Callable[[str], Awaitable[list[dict[str, JsonValue]]]], key: str
) -> tuple[list[dict[str, JsonValue]], list[str]]:
    """Join the rows of every usual spelling, since these sources match letters exactly.

    The name without its legal ending is asked for only when nothing else finds a row.
    """
    wanted = WantedName(name)
    rows: dict[str, dict[str, JsonValue]] = {}
    asked: list[str] = []
    for spelling in spellings(name, most=6):
        asked.append(spelling)
        rows |= {str(row.get(key) or row.get("name")): row for row in await ask(spelling)}
    for spelling in [] if rows else spellings(bare_name(name), most=6):
        if spelling.upper() not in map(str.upper, asked):
            asked.append(spelling)
            rows |= {str(row.get(key) or row.get("name")): row for row in await ask(spelling)}
    for row in rows.values():
        # TDLR writes PERSON (COMPANY), and either one can be the asked name.
        name = str(row.get("name"))
        row["name_match"] = wanted.label(name, *re.findall(r"\(([^()]+)\)$", name))
    near: dict[str, int] = {match: at for at, match in enumerate(MATCHES)}
    return sorted(rows.values(), key=lambda row: near.get(str(row["name_match"]), 9)), asked


def _skipped(count: int, what: str) -> dict[str, JsonValue]:
    if not count:
        return {}
    return {"note": f"{count} {what} could not be read and were left out."}


# ------------------------------------------------------------------ TDLR licenses


# The license types on TDLR's own search form, by name.
_TEXAS: dict[str, Any] = json.loads(
    files("pergamon.data").joinpath("texas_license_types.json").read_text("utf-8")
)
_TEXAS_TYPES: dict[str, str] = _TEXAS["license_types"]
_TEXAS_TABLE = (
    "portal-data-texas-gov:records.query with dataset_id 7358-krk7 reads the "
    "state's own table of these licenses"
)
_TEXAS_OTHERS = (
    "TDLR does not license every trade. Asbestos and lead firms are with the Texas Department of "
    "State Health Services, plumbers with the State Board of Plumbing Examiners and pest control "
    "with the Department of Agriculture. Texas has no state license for general contractors or "
    "roofers."
)


def _texas_moved(code: str) -> None:
    """TDLR moved some types to other systems. This form still offers them and finds none."""
    page = cast(dict[str, str], _TEXAS["elsewhere"]).get(code)
    if page is None:
        return
    name = next((each for each, known in _TEXAS_TYPES.items() if known == code), code)
    raise InvalidOptions(
        f"TDLR keeps {name} in another system, at {page}, and this list has none of them."
        + (f" {_TEXAS_TABLE}." if code in _TEXAS["in_open_table"] else "")
    )


def _texas_type(trade: str) -> tuple[str, str]:
    """The one license type that the words name, or an error with the choices."""
    words = [word.rstrip("s") for word in re.findall(r"[a-z]+", trade.casefold())]
    aliases = {"hvac": ["air", "conditioning", "contractor"], "towing": ["tow", "truck"]}
    words = [part for word in words for part in aliases.get(word, [word])]
    found = {
        name: code
        for name, code in _TEXAS_TYPES.items()
        if words and all(re.search(rf"\b{word}", name.casefold()) for word in words)
    }
    exact = {n: c for n, c in found.items() if n.casefold() == trade.casefold()}
    found = exact or found
    if len(set(found.values())) != 1:
        raise InvalidOptions(
            f"{len(found)} TDLR license types fit {trade}. Choose one"
            if found
            else f"No TDLR license type fits {trade}. {_TEXAS_OTHERS}",
            details={"license_types": list(found or _TEXAS_TYPES)},
        )
    return next(iter(found.items()))


class TDLRLicenseOptions(BaseModel, extra="forbid"):
    trade: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description=(
            "Trade in words, such as electricians, air conditioning contractors, elevator "
            "contractors, tow truck operators, barber shops or cosmetology salons."
        ),
    )
    license_type: str | None = Field(
        default=None,
        pattern=r"^[A-Z0-9_-]{1,40}$",
        description="TDLR license type code, e.g. AIRREF. Use trade when you do not know it.",
    )
    name: str | None = Field(default=None, min_length=2, max_length=60)
    license_number: str | None = Field(default=None, pattern=r"^[A-Za-z0-9-]{1,20}$")
    city: str | None = Field(default=None, min_length=2, max_length=50)
    county: str | None = Field(default=None, min_length=2, max_length=50)
    zip_code: str | None = Field(default=None, pattern=r"^\d{5}$")
    limit: int = Field(default=20, ge=1, le=100)

    @model_validator(mode="after")
    def require_filter(self) -> TDLRLicenseOptions:
        if self.trade and self.license_type:
            raise ValueError("Give trade or license_type, not both")
        if not any(
            (
                self.trade,
                self.license_type,
                self.name,
                self.license_number,
                self.city,
                self.county,
                self.zip_code,
            )
        ):
            raise ValueError(
                "Provide at least one filter: trade, license_type, name, license_number, "
                "city, county or zip_code"
            )
        return self


class TexasTDLRAdapter(SourceAdapter):
    provider_id = "texas-tdlr-licenses"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"licenses.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Texas TDLR Active Licenses",
            description=(
                "Search the Texas Department of Licensing and Regulation active license list "
                "by type, name, number, city, county or ZIP."
            ),
            homepage="https://www.tdlr.texas.gov/LicenseSearch/",
            license="Texas public record; verify current status before relying on a row",
            attribution="Texas Department of Licensing and Regulation (TDLR)",
            capabilities=(
                CapabilityDescriptor(
                    id="licenses.search",
                    summary=(
                        "Which electricians, air conditioning or elevator contractors, tow truck "
                        "operators and salons in this Texas city have an active license, and "
                        "what is their phone?"
                    ),
                    input_model=TDLRLicenseOptions,
                ),
            ),
        )

    @staticmethod
    def _rows(html: str) -> tuple[list[dict[str, JsonValue]], int | None, int]:
        rows: list[dict[str, JsonValue]] = []
        skipped = 0
        for row_html in re.split(r"(?i)<tr\b", html)[1:]:
            cells = re.split(r"(?i)<td\b[^>]*>", row_html)[1:]
            texts = [_clean(re.split(r"(?i)</td>", cell, maxsplit=1)[0]) for cell in cells]
            if not re.search(r"SearchResultDetail", row_html, re.I):
                continue
            if len(texts) < 7 or not texts[0]:
                skipped += 1
                continue
            href_match = re.search(r'href="([^"]*SearchResultDetail[^"]*)"', row_html, re.I)
            href = unescape(href_match.group(1)) if href_match else ""
            rows.append(
                {
                    "license_number": texts[0],
                    "expiration_date": texts[1],
                    "name": texts[2],
                    "city": texts[3],
                    "zip": texts[4],
                    "county": texts[5],
                    "phone": texts[6],
                    "detail_url": _detail_url(href),
                }
            )
        text = _visible_text(html)
        total_match = re.search(r"([\d,]+)\s+Records?\s+Found", text, re.I) or re.search(
            r"([\d,]+)\s+Records?\s+Retrieved", text, re.I
        )
        total = int(total_match.group(1).replace(",", "")) if total_match else None
        # The count sits above each license type, so a page with no match may not have one.
        states_none = total == 0 or "License Data Search Results" in text
        if not rows and (skipped or total or not states_none):
            raise _unread("TDLR", "no license matches")
        return rows, total, skipped

    @staticmethod
    def _only(html: str, url: str) -> dict[str, JsonValue] | None:
        """TDLR opens the license itself, and no list, when exactly one fits."""
        found = re.search(
            r"(?is)Other Information\s*</th>.*?<td\b[^>]*>(.*?)</td>(.*)</table>", html
        )
        if "/SearchResultDetail.asp" not in url or not found:
            return None
        lines = [_clean(line) for line in re.split(r"(?i)<br\s*/?>|<hr\s*/?>", found[1])]
        person, firm = [*lines, "", ""][:2]
        text = _clean(re.sub(r"(?i)<br\s*/?>", " | ", found[2])) + " |"

        def value(label: str) -> str:
            held = re.search(rf"{label}: ([^|]*)", text)
            return held[1].strip() if held else ""

        if not person or not value("License #"):
            return None
        county = next((line[7:].strip() for line in lines if line.startswith("County:")), "")
        return {
            "license_number": value("License #"),
            "expiration_date": value("Expiration Date"),
            "name": f"{person} ({firm})" if firm else person,
            "city": "",
            "zip": "",
            "county": county,
            "phone": "",
            "status": value("License Status"),
            "first_issued": value("Original License Issue Date"),
            "detail_url": _detail_url(url.rsplit("/", 1)[1]),
        }

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "licenses.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(TDLRLicenseOptions, options)
        kind = _texas_type(opts.trade) if opts.trade else None
        code = kind[1] if kind else opts.license_type or ""
        _texas_moved(code)
        urls: list[str] = []
        shown, skipped, totals = 0, 0, dict[str, int | None]()

        async def ask(name: str) -> list[dict[str, JsonValue]]:
            nonlocal shown, skipped
            form = {
                "tdlr_status": code,
                "pht_lic": opts.license_number or "",
                "pht_expdt": "",
                "pht_oth_name": name,
                "Select_name_search_type": "",
                "phy_city": opts.city or "",
                "phy_cnty": opts.county or "",
                "phy_zip": opts.zip_code or "",
                "B1": "Search",
            }
            result = await self._http.post_form(
                "https://www.tdlr.texas.gov/LicenseSearch/SearchResultsListBrowse.asp?from=search",
                allowed_hosts=("www.tdlr.texas.gov",),
                form=form,
            )
            ensure_success(result, provider=self.provider_id)
            if one := self._only(result.text, result.url):
                found, totals[name], bad = [one], 1, 0
            else:
                found, totals[name], bad = self._rows(result.text)
            urls[:] = [result.url]
            shown, skipped = max(shown, len(found)), skipped + bad
            return found

        asked: list[str] = []
        if opts.name:
            rows, asked = await _by_spelling(opts.name, ask, "license_number")
        else:
            rows = await ask("")
        largest = max((count for count in totals.values() if count), default=0)
        cut = largest > shown
        # The searches can find the same license twice, so only a full list has an exact count.
        total = (largest if len(totals) == 1 else None) if cut else len(rows)
        if not rows and None in totals.values():
            total = None
        limited = rows[: opts.limit]
        primitives: list[Primitive] = []
        for row in limited:
            license_number = str(row["license_number"])
            name = str(row["name"]) or license_number
            url = cast("str | None", row["detail_url"])
            primitives.append(
                Entity(
                    id=primitive_id(self.provider_id, license_number),
                    provider=self.provider_id,
                    title=name[:300],
                    name=name[:300],
                    entity_type="tdlr_licensee",
                    url=url,
                    identifiers={"license_number": license_number},
                    attributes={key: row[key] for key in row if key != "detail_url"},
                )
            )
        return AdapterResult(
            data={
                "licenses": cast(JsonValue, limited),
                "count": len(limited),
                "total": total,
                **({"license_type": kind[0]} if kind else {}),
                **_skipped(skipped, "licenses"),
                **({} if limited else {"no_match": _TEXAS_OTHERS}),
                **(
                    {"names_searched": cast(JsonValue, asked), "name_note": CANDIDATE_NOTE}
                    if asked
                    else {}
                ),
                **(
                    {
                        "note": f"TDLR shows the first {shown} licenses. Add a city, county, "
                        f"ZIP or name, or read them all: {_TEXAS_TABLE}."
                    }
                    if cut
                    else {}
                ),
            },
            source_urls=urls,
            page=Page(next_cursor=None, total=total),
            primitives=primitives,
            cache_ttl_seconds=3600,
        )


# ------------------------------------------------------- Texas Comptroller status


class TexasComptrollerOptions(BaseModel, extra="forbid"):
    name: str | None = Field(default=None, min_length=2, max_length=60)
    taxpayer_id: str | None = Field(default=None, pattern=r"^\d{9}(\d{2})?$")
    file_number: str | None = Field(default=None, pattern=r"^\d{1,20}$")
    limit: int = Field(default=20, ge=1, le=500)

    @model_validator(mode="after")
    def one_identifier(self) -> TexasComptrollerOptions:
        supplied = sum(bool(value) for value in (self.name, self.taxpayer_id, self.file_number))
        if supplied != 1:
            raise ValueError("Provide exactly one of name, taxpayer_id or file_number")
        return self


class TexasComptrollerAdapter(SourceAdapter):
    provider_id = "texas-comptroller-franchise-tax"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"account_status.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Texas Comptroller Franchise Tax Account Status",
            description=(
                "Search the Texas Comptroller public franchise tax account status lookup "
                "by entity name, taxpayer number or file number."
            ),
            homepage="https://mycpa.cpa.state.tx.us/coa/Index.html",
            license="Texas public record; verify account status on the official page",
            attribution="Texas Comptroller of Public Accounts",
            capabilities=(
                CapabilityDescriptor(
                    id="account_status.search",
                    summary="Search Texas franchise tax account status records.",
                    input_model=TexasComptrollerOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "account_status.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(TexasComptrollerOptions, options)
        urls: list[str] = []
        skipped = 0
        common: list[str] = []

        async def ask(key: str, value: str) -> list[dict[str, JsonValue]]:
            nonlocal skipped
            try:
                named, url, bad = await self._accounts({key: value})
            except InvalidOptions:
                # Another spelling can be too common when the typed one is not.
                if value in (opts.name, opts.taxpayer_id, opts.file_number):
                    raise
                common.append(value)
                return []
            urls.append(url)
            skipped += bad
            return named

        asked: list[str] = []
        if opts.name:
            named, asked = await _by_spelling(
                opts.name, lambda name: ask("name", name), "taxpayerId"
            )
        elif opts.taxpayer_id:
            named = await ask("taxpayerId", opts.taxpayer_id)
        else:
            named = await ask("fileNumber", opts.file_number or "")
        rows = named[: opts.limit]
        primitives: list[Primitive] = []
        for row in rows:
            name = str(row.get("name") or "").strip()
            taxpayer_id = str(row.get("taxpayerId") or "").strip()
            primitives.append(
                Organization(
                    id=primitive_id(self.provider_id, taxpayer_id or name),
                    provider=self.provider_id,
                    title=name[:300],
                    name=name[:300],
                    legal_name=name[:300],
                    identifiers={"taxpayer_id": taxpayer_id} if taxpayer_id else {},
                    url=self.descriptor.homepage,
                    attributes=dict(row),
                )
            )
        return AdapterResult(
            data={
                "organizations": cast(JsonValue, rows),
                "count": len(rows),
                "total": len(named),
                **({"names_too_common": cast(JsonValue, common)} if common else {}),
                **(
                    {"names_searched": cast(JsonValue, asked), "name_note": CANDIDATE_NOTE}
                    if asked
                    else {}
                ),
                **_skipped(skipped, "accounts"),
            },
            source_urls=urls[:1],
            primitives=primitives,
            cache_ttl_seconds=3600,
        )

    async def _accounts(
        self, params: dict[str, str]
    ) -> tuple[list[dict[str, JsonValue]], str, int]:
        """Accounts for one search, its address and how many rows had no name."""
        result = await self._http.get(
            "https://comptroller.texas.gov/data-search/franchise-tax",
            allowed_hosts=("comptroller.texas.gov",),
            params=params,
        )
        if result.status_code == 413:
            try:
                rejected = as_object(result.json(), context="Texas Comptroller response")
            except Exception:
                rejected = {}
            reason = str(rejected.get("error") or "Search returned too many entries.")
            raise InvalidOptions(f"Texas Comptroller requires a narrower search: {reason}")
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="Texas Comptroller response")
        if payload.get("success") is not True:
            raise UpstreamError(f"Texas Comptroller search rejected: {payload.get('error')}")
        listed = payload.get("data")
        stated = optional_int(payload.get("count"))
        if listed is None and stated == 0:
            listed = []
        if not isinstance(listed, list) or (not listed and stated):
            raise _unread("Texas Comptroller", "no account matches")
        named = [
            item
            for item in listed
            if isinstance(item, dict) and str(item.get("name") or "").strip()
        ]
        if listed and not named:
            raise _unread("Texas Comptroller", "no account matches")
        return named, result.url, len(listed) - len(named)


# --------------------------------------------------------------- FMCSA SAFER


# FMCSA's monthly carrier file. It answers without a token. The full register az4n-8mr2 rarely does.
_SAFER_FILE = "kjg3-diqy"
_SAFER_FIELDS = {
    "usdot_number": "USDOT Number",
    "legal_name": "Legal Name",
    "dba_name": "DBA Name",
    "physical_address": "Physical Address",
    "phone": "Phone",
    "mailing_address": "Mailing Address",
    "duns_number": "DUNS Number",
    "power_units": "Power Units",
    "drivers": "Drivers",
    "usdot_status": "USDOT Status",
    "mcs150_form_date": "MCS-150 Form Date",
    "mcs150_mileage": "MCS-150 Mileage (Year)",
    "operating_authority_status": "Operating Authority Status",
}


# What sources with only one vehicle count cannot tell, by its name in fmcsa-fleets.
FLEET_MEASURES = ("total_trucks", "straight_trucks", "buses", "equipment")
POWER_UNITS_ONLY = (
    "power_units counts trucks, truck tractors, buses, vans and limousines together, owned and "
    "leased. This source does not split them, so it cannot show how many are trucks or how many "
    "are owned."
)


class FmcsaCarrierOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=1, max_length=60)
    kind: Literal["USDOT", "MC_MX", "NAME"] = "USDOT"


class FmcsaSaferAdapter(SourceAdapter):
    provider_id = "fmcsa-safer"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"carriers.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FMCSA SAFER Carrier Snapshot",
            description=(
                "Read a motor carrier company snapshot from FMCSA SAFER by USDOT number, "
                "MC/MX number or legal name. Its only vehicle count is power units, owned and "
                "leased together."
            ),
            homepage="https://safer.fmcsa.dot.gov/CompanySnapshot.aspx",
            license=(
                "U.S. Government public data; verify authority and insurance on FMCSA "
                "before relying on it"
            ),
            attribution="Federal Motor Carrier Safety Administration (FMCSA)",
            capabilities=(
                CapabilityDescriptor(
                    id="carriers.get",
                    summary="Read one FMCSA SAFER Company Snapshot record.",
                    input_model=FmcsaCarrierOptions,
                ),
            ),
        )

    @staticmethod
    def _cells(html: str) -> dict[str, str]:
        """Read label and value pairs. FMCSA leaves some cells open and nests tables in others."""
        values: dict[str, str] = {}
        for match in re.finditer(
            r"<TH\b[^>]*>((?:(?!<TH\b).)*?)</TH>\s*<TD\b[^>]*>(.*?)(?=</?T[DHR]\b|</?TABLE\b)",
            re.sub(r"<!--.*?-->", " ", html, flags=re.S),
            re.S | re.I,
        ):
            label = _clean(match.group(1)).rstrip(":").strip()
            value = _clean(re.sub(r"<br\s*/?>", " ", match.group(2), flags=re.I))
            if label and label not in values:
                values[label] = value
        return values

    @staticmethod
    def _carriers_listed(html: str) -> list[JsonValue]:
        """Read the page of possible matches that a name search returns."""
        found: dict[str, JsonValue] = {}
        for link, label in re.findall(r"<a\b([^>]*)>(.*?)</a>", html, re.S | re.I):
            number = re.search(r"[?&]query_string=(\d+)", unescape(link), re.I)
            by_number = re.search(r"[?&]query_param=USDOT\b", unescape(link), re.I)
            if number and by_number and _clean(label):
                found.setdefault(number.group(1), _clean(label))
        return [{"usdot_number": number, "name": name} for number, name in found.items()]

    @classmethod
    def _parse(
        cls, html: str, raw_query: str, kind: str = "USDOT"
    ) -> tuple[dict[str, JsonValue], list[str]]:
        """Return the carrier and the names of the fields that the page did not show."""
        values = cls._cells(html)
        # A company found by its MC number or name may have a blank USDOT cell.
        numbered = values.get("USDOT Number") or (kind != "USDOT" and "USDOT Number" in values)
        if values.get("Legal Name") and numbered:
            fields: dict[str, JsonValue] = {"query": raw_query}
            fields.update({key: values.get(label, "") for key, label in _SAFER_FIELDS.items()})
            fields["counts_note"] = POWER_UNITS_ONLY
            fields["measures_not_given"] = list(FLEET_MEASURES)
            return fields, [key for key, label in _SAFER_FIELDS.items() if label not in values]
        text = _visible_text(html)
        asked = f"{kind} {raw_query}"
        if re.search(r"The record matching .{1,200}? is INACTIVE in the SAFER", text, re.I):
            raise ResourceNotFound(
                f"FMCSA SAFER has {asked} on file as INACTIVE and shows no snapshot for it. The "
                "carrier exists in its records",
                details={"usdot_status": "INACTIVE"},
            )
        no_record = re.search(r"\b(?:No records matching|Record Not Found)\b", text, re.I)
        if "SAFER" in text and no_record:
            raise ResourceNotFound(f"FMCSA SAFER says it has no record for {asked}")
        carriers = cls._carriers_listed(html) if kind != "USDOT" else []
        if carriers:
            raise InvalidOptions(
                f"FMCSA SAFER lists {len(carriers)} possible carriers for {asked}. Choose one and "
                "call again with its USDOT number and kind USDOT",
                details={"candidates": carriers[:20], "candidate_count": len(carriers)},
            )
        raise UpstreamError("FMCSA SAFER sent a page that could not be read")

    async def _snapshot(self, opts: FmcsaCarrierOptions) -> HttpResult:
        result = await self._http.post_form(
            "https://safer.fmcsa.dot.gov/query.asp",
            allowed_hosts=("safer.fmcsa.dot.gov",),
            form={
                "searchtype": "ANY",
                "query_type": "queryCarrierSnapshot",
                "query_param": opts.kind,
                "query_string": opts.query,
            },
        )
        ensure_success(result, provider=self.provider_id)
        return result

    @staticmethod
    def _with_next_step(exc: UpstreamError, opts: FmcsaCarrierOptions) -> UpstreamError:
        """Say where else FMCSA publishes the same carrier when SAFER gives no answer."""
        query = opts.query.strip()
        where: dict[str, JsonValue]
        if opts.kind == "USDOT" and query.isdecimal():
            where = {"column": "dot_number", "op": "eq", "value": str(int(query))}
        elif opts.kind == "NAME":
            where = {"column": "legal_name", "op": "contains", "value": query.upper()}
        else:
            return exc
        error = type(exc)(
            f"{exc.message}. This says nothing about the carrier. Next, look it up in FMCSA's "
            f"monthly carrier file with portal-data-transportation-gov:records.query, dataset_id "
            f"{_SAFER_FILE}, filtered on {where['column']}. That file covers active interstate "
            "and hazmat carriers, so a missing row there proves nothing",
            details={
                "next_call": {
                    "provider": "portal-data-transportation-gov",
                    "capability": "records.query",
                    "options": {"dataset_id": _SAFER_FILE, "filters": [where], "limit": 5},
                }
            },
            upstream_status=exc.upstream_status,
        )
        error.headers = exc.headers
        return error

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "carriers.get":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(FmcsaCarrierOptions, options)
        try:
            result = await self._snapshot(opts)
            fields, absent = self._parse(result.text, opts.query, opts.kind)
        except UpstreamError as exc:
            raise self._with_next_step(exc, opts) from exc
        identifiers = {key: str(fields[key]) for key in ("usdot_number",) if fields.get(key)}
        name = str(fields["legal_name"])
        primitive = Organization(
            id=primitive_id(self.provider_id, identifiers.get("usdot_number") or name),
            provider=self.provider_id,
            title=name[:300],
            name=name[:300],
            legal_name=name[:300],
            headquarters=str(fields.get("physical_address") or "") or None,
            identifiers=identifiers,
            url=result.url,
            attributes=fields,
        )
        return AdapterResult(
            data={
                "carrier": cast(JsonValue, fields),
                "count": 1,
                **(
                    {
                        "note": (
                            f"The page did not show {', '.join(absent)}. A blank there does not "
                            "mean that FMCSA has no value."
                        )
                    }
                    if absent
                    else {}
                ),
            },
            source_urls=[result.url],
            primitives=[primitive],
            cache_ttl_seconds=86400,
        )


# ---------------------------------------------------------------- FEMA NFHL


class FemaFloodOptions(BaseModel, extra="forbid"):
    latitude: float = Field(ge=-90, le=90)
    longitude: float = Field(ge=-180, le=180)


class FemaFloodAdapter(SourceAdapter):
    provider_id = "fema-nfhl"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"flood_zones.lookup"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="FEMA National Flood Hazard Layer",
            description=(
                "Look up FEMA flood hazard zones at a latitude and longitude through the "
                "public NFHL MapServer."
            ),
            homepage="https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer",
            license=(
                "FEMA public data; verify the effective FIRM panel before relying on a "
                "flood determination"
            ),
            attribution="Federal Emergency Management Agency (FEMA), National Flood Hazard Layer",
            capabilities=(
                CapabilityDescriptor(
                    id="flood_zones.lookup",
                    summary="Return FEMA flood hazard zones intersecting one WGS84 point.",
                    input_model=FemaFloodOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "flood_zones.lookup":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(FemaFloodOptions, options)
        result = await self._http.get(
            "https://hazards.fema.gov/arcgis/rest/services/public/NFHL/MapServer/28/query",
            allowed_hosts=("hazards.fema.gov",),
            params={
                "f": "json",
                "geometry": f"{opts.longitude},{opts.latitude}",
                "geometryType": "esriGeometryPoint",
                "inSR": 4326,
                "outFields": "DFIRM_ID,FLD_ZONE,ZONE_SUBTY",
                "returnGeometry": "false",
            },
        )
        ensure_success(result, provider=self.provider_id)
        payload = as_object(result.json(), context="FEMA NFHL response")
        raw_features = payload.get("features")
        if not isinstance(raw_features, list):
            raise _unread("FEMA flood map", "the point has no flood zone")
        zones: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for raw in raw_features:
            feature = raw if isinstance(raw, dict) else {}
            found = feature.get("attributes")
            attributes = found if isinstance(found, dict) else {}
            zone = str(attributes.get("FLD_ZONE") or "").strip()
            dfirm = str(attributes.get("DFIRM_ID") or "").strip()
            if not zone and not dfirm:
                continue
            row: dict[str, JsonValue] = {
                "dfirm_id": dfirm,
                "flood_zone": zone,
                "zone_subtype": attributes.get("ZONE_SUBTY"),
            }
            zones.append(row)
            title = f"Flood zone {zone or 'unknown'}"
            if dfirm:
                title += f" ({dfirm})"
            primitives.append(
                Entity(
                    id=primitive_id(self.provider_id, dfirm, zone, opts.latitude, opts.longitude),
                    provider=self.provider_id,
                    title=title,
                    name=title,
                    entity_type="flood_hazard_zone",
                    identifiers={
                        key: value
                        for key, value in (("dfirm_id", dfirm), ("flood_zone", zone))
                        if value
                    },
                    attributes={
                        "latitude": opts.latitude,
                        "longitude": opts.longitude,
                        **row,
                    },
                )
            )
        if raw_features and not zones:
            raise _unread("FEMA flood map", "the point has no flood zone")
        return AdapterResult(
            data={
                "latitude": opts.latitude,
                "longitude": opts.longitude,
                "zones": cast(JsonValue, zones),
                "count": len(zones),
                **_skipped(len(raw_features) - len(zones), "zones"),
            },
            source_urls=[result.url],
            primitives=primitives,
            cache_ttl_seconds=86400,
        )


# --------------------------------------------------- Consolidated Screening List


CSL_URL = "https://data.trade.gov/downloadable_consolidated_screening_list/v1/consolidated.csv"
CSL_HOSTS = ("data.trade.gov",)
CSL_COLUMNS = (
    "_id",
    "source",
    "entity_number",
    "type",
    "programs",
    "name",
    "title",
    "addresses",
    "alt_names",
    "citizenships",
    "dates_of_birth",
    "nationalities",
    "places_of_birth",
    "source_list_url",
    "ids",
    "remarks",
)


class ScreeningSearchOptions(BaseModel, extra="forbid"):
    query: str = Field(min_length=2, max_length=200)
    limit: int = Field(default=10, ge=1, le=100)


class ConsolidatedScreeningAdapter(SourceAdapter):
    provider_id = "consolidated-screening-list"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"entities.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Consolidated Screening List",
            description=(
                "Search the U.S. trade.gov Consolidated Screening List downloaded as a "
                "bulk CSV snapshot."
            ),
            homepage="https://www.trade.gov/consolidated-screening-list",
            license="U.S. Government public data; screening hits require review before any action",
            attribution="U.S. Department of Commerce, International Trade Administration",
            capabilities=(
                CapabilityDescriptor(
                    id="entities.search",
                    summary="Search screened parties by name or alias.",
                    input_model=ScreeningSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "entities.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(ScreeningSearchOptions, options)
        table = await load_csv_snapshot(
            self._http,
            provider=self.provider_id,
            url=CSL_URL,
            allowed_hosts=CSL_HOSTS,
            columns=CSL_COLUMNS,
        )
        needle = opts.query.casefold()
        matches: list[tuple[int, dict[str, str]]] = []
        for row in table.rows:
            name = row.get("name", "")
            aliases = row.get("alt_names", "")
            haystack = f"{name} {aliases}".casefold()
            if needle not in haystack:
                continue
            score = 2 if needle in name.casefold() else 1
            matches.append((score, row))
        matches.sort(key=lambda item: (-item[0], item[1].get("name", "")))
        total = len(matches)
        limited = [row for _, row in matches[: opts.limit]]
        primitives: list[Primitive] = []
        for row in limited:
            name = row.get("name", "").strip()
            if not name:
                continue
            key = row.get("_id") or row.get("entity_number") or name
            identifiers = {
                key_: value
                for key_, value in (
                    ("entity_number", row.get("entity_number", "")),
                    ("source", row.get("source", "")),
                )
                if value
            }
            primitives.append(
                Entity(
                    id=primitive_id(self.provider_id, key),
                    provider=self.provider_id,
                    title=name[:300],
                    name=name[:300],
                    entity_type="screened_party",
                    url=row.get("source_list_url") or None,
                    identifiers=identifiers,
                    attributes=dict(row),
                )
            )
        return AdapterResult(
            data={
                "query": opts.query,
                "entities": cast(JsonValue, limited),
                "count": len(limited),
                "total": total,
                "snapshot_fetched_at": table.fetched_at.isoformat(),
            },
            source_urls=[table.source_url],
            page=Page(total=total, next_cursor=None),
            primitives=primitives,
            cache_ttl_seconds=86400,
        )


# ------------------------------------------------------ NOAA Storm Events


STORM_DIR = "https://www.ncei.noaa.gov/pub/data/swdi/stormevents/csvfiles/"
STORM_HOSTS = ("www.ncei.noaa.gov",)
STORM_COLUMNS = (
    "EVENT_ID",
    "STATE",
    "CZ_NAME",
    "EVENT_TYPE",
    "BEGIN_DATE_TIME",
    "END_DATE_TIME",
    "DEATHS_DIRECT",
    "INJURIES_DIRECT",
    "DAMAGE_PROPERTY",
    "BEGIN_LAT",
    "BEGIN_LON",
    "WFO",
)
_STORM_INDEX: dict[int, str] = {}
_STORM_INDEX_AT = datetime.min.replace(tzinfo=UTC)


class StormEventOptions(BaseModel, extra="forbid"):
    year: int = Field(default=2025, ge=1950, le=2026)
    state: str | None = Field(default=None, min_length=2, max_length=50)
    event_type: str | None = Field(default=None, min_length=2, max_length=80)
    limit: int = Field(default=20, ge=1, le=100)


class NoaaStormEventsAdapter(SourceAdapter):
    provider_id = "noaa-storm-events"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"events.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="NOAA Storm Events Database",
            description="Search NOAA NCEI Storm Events detail files by year, state and event type.",
            homepage="https://www.ncei.noaa.gov/pub/data/swdi/stormevents/csvfiles/",
            license="U.S. Government public data; event reports are preliminary and revisable",
            attribution=(
                "NOAA National Centers for Environmental Information (NCEI), Storm Events Database"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="events.search",
                    summary="Search storm events for a year, state and event type.",
                    input_model=StormEventOptions,
                ),
            ),
        )

    async def _file_url(self, year: int) -> str:
        global _STORM_INDEX_AT
        now = datetime.now(UTC)
        if _STORM_INDEX and now - _STORM_INDEX_AT < timedelta(days=1):
            note_held(_STORM_INDEX_AT)
        else:
            result = await self._http.get(STORM_DIR, allowed_hosts=STORM_HOSTS, timeout_seconds=30)
            ensure_success(result, provider=self.provider_id)
            candidates: dict[int, tuple[str, str]] = {}
            for href in re.findall(r'href="([^"]+)"', result.text):
                match = re.search(r"StormEvents_details-ftp_v1\.0_d(\d{4})_c(\d{8})\.csv\.gz", href)
                if match:
                    y, version = int(match.group(1)), match.group(2)
                    if y not in candidates or version > candidates[y][1]:
                        candidates[y] = (href, version)
            if not candidates:
                raise _unread("NOAA file list", "there are no storm events")
            _STORM_INDEX.clear()
            for y, (href, _version) in candidates.items():
                _STORM_INDEX[y] = urljoin(STORM_DIR, href)
            _STORM_INDEX_AT = now
        if year not in _STORM_INDEX:
            raise UpstreamError(f"NOAA Storm Events has no detail file for {year}")
        return _STORM_INDEX[year]

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "events.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        opts = cast(StormEventOptions, options)
        url = await self._file_url(opts.year)
        table = await load_csv_snapshot(
            self._http,
            provider=self.provider_id,
            url=url,
            allowed_hosts=STORM_HOSTS,
            gzip_encoded=True,
            encoding="latin-1",
            columns=STORM_COLUMNS,
        )
        state_filter = opts.state.casefold() if opts.state else None
        type_filter = opts.event_type.casefold() if opts.event_type else None
        matches = []
        for row in table.rows:
            if state_filter and state_filter not in row.get("STATE", "").casefold():
                continue
            if type_filter and type_filter not in row.get("EVENT_TYPE", "").casefold():
                continue
            matches.append(row)
        total = len(matches)
        limited = matches[: opts.limit]
        primitives: list[Primitive] = []
        for row in limited:
            event_id = row.get("EVENT_ID", "")
            state = row.get("STATE", "")
            event_type = row.get("EVENT_TYPE", "")
            county = row.get("CZ_NAME", "")
            title = f"{event_type} — {county.title()}, {state.title()}".strip(" —,")
            started = None
            raw_date = row.get("BEGIN_DATE_TIME", "")
            if raw_date:
                try:
                    started = datetime.strptime(raw_date, "%d-%b-%y %H:%M:%S").replace(tzinfo=UTC)
                except ValueError:
                    started = None
            primitives.append(
                Event(
                    id=primitive_id(
                        self.provider_id, event_id or title, row.get("BEGIN_DATE_TIME") or ""
                    ),
                    provider=self.provider_id,
                    title=title[:300],
                    name=title[:300],
                    start_at=started,
                    location=f"{county.title()}, {state.title()}" if county or state else None,
                    organizer=row.get("WFO") or None,
                    identifiers={"event_id": event_id} if event_id else {},
                    attributes=dict(row),
                )
            )
        return AdapterResult(
            data={
                "year": opts.year,
                "events": cast(JsonValue, limited),
                "count": len(limited),
                "total": total,
                "snapshot_fetched_at": table.fetched_at.isoformat(),
            },
            source_urls=[table.source_url],
            page=Page(total=total, next_cursor=None),
            primitives=primitives,
            cache_ttl_seconds=86400,
        )
