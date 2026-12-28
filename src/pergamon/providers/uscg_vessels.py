"""US Coast Guard vessel records, from the web service of its Port State Information Exchange.

The Coast Guard offers PSIX as a search page and as a web service for programs. This reader calls
the service. It answers with every vessel that fits at once, where the page shows ten at a time.
The register names no owner and no operator.
"""

from __future__ import annotations

import asyncio
import html
import re
from collections import Counter
from xml.sax.saxutils import escape

from defusedxml import DefusedXmlException
from defusedxml import ElementTree as SafeElementTree
from pydantic import BaseModel, Field, JsonValue, field_validator, model_validator

from pergamon.company_names import ENDINGS, WantedName, name_words
from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Entity
from pergamon.providers.base import SourceAdapter

HOST = "cgmix.uscg.mil"
_ALLOWED_HOSTS = (HOST,)
_NAMESPACE = f"https://{HOST}"
_OPERATION = "getVesselSummaryXMLString"
SERVICE_URL = f"https://{HOST}/XML/PSIXData.asmx"
SEARCH_URL = f"https://{HOST}/PSIX/PSIXSearch.aspx"
_TIMEOUT_SECONDS = 60.0
_CACHE_SECONDS = 86_400  # The Coast Guard publishes a new snapshot each week.

# The kinds of service that the register uses.
_SERVICES = (
    "Commercial Fishing Vessel",
    "Fish Processing Vessel",
    "Fishing Tender",
    "Freight Barge",
    "Freight Ship",
    "In-service \u2013 Inspected",
    "Industrial Vessel",
    "Mobile Offshore Drilling Unit",
    "Not in vessel service",
    "Offshore Supply Vessel",
    "Oil Recovery",
    "Passenger (Inspected)",
    "Passenger (Uninspected)",
    "Passenger Barge  (Inspected)",
    "Passenger Barge  (Uninspected)",
    "Public Freight",
    "Public Tankship/Barge",
    "Public Vessel, Unclassified",
    "Recreational",
    "Research Vessel",
    "School Ship",
    "Tank Barge",
    "Tank Ship",
    "Towing Vessel",
    "Unclassified",
    "Unknown",
)
_FIELDS = {
    "VesselId": "vessel_id",
    "VesselName": "vessel_name",
    "StatusLookupName": "service_status",
    "OutOfServiceDate": "out_of_service_since",
    "Identification": "official_number",
    "VesselCallSign": "call_sign",
    "HIN": "hin",
    "ManufacturerHullNumber": "builder_hull_number",
    "ServiceType": "service_type",
    "CountryLookupName": "flag",
    "ConstructionCompletedYear": "build_year",
}
_COUNTRIES = {"US": "UNITED STATES", "USA": "UNITED STATES", "UK": "UNITED KINGDOM"}

_NOTE = (
    "The register names no owner and no operator. A vessel whose name holds a company's name is a "
    "candidate and no proof that the company owns it. Vessels under other names are missing, so "
    "this is no count of a fleet. Several vessels can share a name, so tell them apart by number. "
    "The Coast Guard updates the register weekly."
)

Vessel = dict[str, JsonValue]


class VesselSearchInput(BaseModel, extra="forbid", str_strip_whitespace=True):
    vessel_name: str | None = Field(
        default=None,
        min_length=2,
        max_length=100,
        description=(
            "Words in the name of the vessel. For a company, use the word it puts on its vessels, "
            "such as MORAN or KIRBY."
        ),
    )
    official_number: str | None = Field(
        default=None,
        min_length=3,
        max_length=30,
        description=(
            "Official number, state number or IMO number. Without an exact match, longer numbers "
            "that hold it are listed."
        ),
    )
    call_sign: str | None = Field(
        default=None, min_length=2, max_length=20, description="Radio call sign, such as WDJ6184."
    )
    hin: str | None = Field(
        default=None,
        min_length=4,
        max_length=30,
        description="Hull Identification Number, or the hull number of the builder.",
    )
    service: str | None = Field(
        default=None,
        min_length=3,
        max_length=60,
        description=(
            "Kind of service or a word of it, such as Towing Vessel, Barge, Passenger or "
            "Commercial Fishing Vessel."
        ),
    )
    flag: str | None = Field(
        default=None,
        min_length=2,
        max_length=60,
        description="Country of the flag, such as United States.",
    )
    build_year: int | None = Field(
        default=None, ge=1800, le=2100, description="Year in which the vessel was completed."
    )
    active_only: bool = Field(
        default=False, description="Keep only vessels that the register marks as Active."
    )
    limit: int = Field(default=20, ge=1, le=100, description="Vessels to return.")
    offset: int = Field(default=0, ge=0, le=10_000, description="Vessels to skip, for paging.")

    @field_validator("vessel_name")
    @classmethod
    def _some_letters(cls, value: str | None) -> str | None:
        if value is not None and not name_words(value):
            raise ValueError("Use at least one letter or number of the name")
        return value

    @model_validator(mode="after")
    def _require_query(self) -> VesselSearchInput:
        has_primary = any((self.vessel_name, self.official_number, self.call_sign, self.hin))
        if not has_primary and not (self.build_year and (self.service or self.flag)):
            raise ValueError(
                "Provide vessel_name, official_number, call_sign, or hin — or combine "
                "build_year with service or flag"
            )
        return self


def _plain(text: str) -> str:
    return " ".join(re.sub(r"[^\w]+", " ", text.casefold()).split())


def _services(asked: str | None) -> list[str]:
    """The register's own names for a kind of service. Barge stands for every kind of barge."""
    if not asked:
        return []
    words = _plain(asked)
    same = [name for name in _SERVICES if _plain(name) == words]
    found = same or [name for name in _SERVICES if f" {words}" in f" {_plain(name)}"]
    if not found:
        names = ", ".join(" ".join(name.split()) for name in _SERVICES)
        raise InvalidOptions(f"The register has no service {asked!r}. It uses: {names}")
    return found


def _search_word(name: str) -> str:
    """The longest word, because the service finds letters and not words."""
    words: list[str] = re.findall(r"[^\W_]+", name.upper())
    return max([word for word in words if word not in ENDINGS] or words, key=len)


def _vessels(document: str) -> list[Vessel]:
    """The rows of one reply. The service sends its XML as text inside another XML document."""
    try:
        reply = SafeElementTree.fromstring(document.encode())
        inner = reply.find(f".//{{{_NAMESPACE}}}{_OPERATION}Result")
        table = (
            SafeElementTree.fromstring((inner.text or "").encode()) if inner is not None else None
        )
    except (SafeElementTree.ParseError, DefusedXmlException) as exc:
        raise UpstreamError("The Coast Guard service sent XML that cannot be read") from exc
    if table is None or table.tag != "NewDataSet":
        raise UpstreamError("The Coast Guard service sent no list of vessels")
    out: list[Vessel] = []
    for row in table:
        vessel: Vessel = {}
        for column, name in _FIELDS.items():
            text = " ".join((row.findtext(column) or "").replace("*", " ").split())
            if text and text != "N/A":
                vessel[name] = text
        if row.tag != "VesselSummary" or "vessel_id" not in vessel:
            raise UpstreamError("The Coast Guard service sent a row without a vessel")
        vessel.setdefault("vessel_name", "Not named")
        year, since = str(vessel.get("build_year") or ""), vessel.get("out_of_service_since")
        if year.isdecimal() and int(year):
            vessel["build_year"] = int(year)
        else:
            vessel.pop("build_year", None)
        if isinstance(since, str):
            vessel["out_of_service_since"] = since[:10]
        out.append(vessel)
    return out


class UscgVesselsAdapter(SourceAdapter):
    provider_id = "uscg-vessels"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="US Coast Guard Vessels (USCG PSIX)",
            description=(
                "Documented and inspected vessels by official number, call sign, hull number, "
                "service, flag or build year, with their status. The owner is never shown."
            ),
            homepage=SEARCH_URL,
            license="U.S. Government public domain (U.S. Coast Guard CGMIX / PSIX)",
            attribution="U.S. Coast Guard, Port State Information Exchange",
            capabilities=(
                CapabilityDescriptor(
                    id="vessels.search",
                    summary=(
                        "Which vessels carry this name, and are they active? Finds ships, tugs, "
                        "barges, ferries and fishing boats by name, number, call sign, service, "
                        "flag or build year."
                    ),
                    input_model=VesselSearchInput,
                ),
            ),
        )

    def primitive_capabilities(self) -> set[str]:
        return {"vessels.search"}

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id == "vessels.search" and isinstance(options, VesselSearchInput):
            return await self._search(options)
        raise UpstreamError(f"Unsupported capability: {capability_id}")

    async def _ask(self, options: VesselSearchInput, flag: str, service: str) -> list[Vessel]:
        asked = {
            "VesselID": "",
            "VesselName": _search_word(options.vessel_name) if options.vessel_name else "",
            "CallSign": options.call_sign or "",
            "VIN": options.official_number or "",
            "HIN": options.hin or "",
            "Flag": flag,
            "Service": service,
            "BuildYear": str(options.build_year or ""),
        }
        fields = "".join(f"<{name}>{escape(value)}</{name}>" for name, value in asked.items())
        body = (
            '<?xml version="1.0" encoding="utf-8"?>'
            '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
            f'<{_OPERATION} xmlns="{_NAMESPACE}">{fields}</{_OPERATION}>'
            "</soap:Body></soap:Envelope>"
        )
        try:
            result = await self._http.post_text(
                SERVICE_URL,
                allowed_hosts=_ALLOWED_HOSTS,
                text=body,
                headers={
                    "Content-Type": "text/xml; charset=utf-8",
                    "SOAPAction": f'"{_NAMESPACE}/{_OPERATION}"',
                },
                timeout_seconds=_TIMEOUT_SECONDS,
            )
        except UpstreamResponseTooLarge as exc:
            raise InvalidOptions(
                "Too many vessels fit this search. Add a word of the name, a service, a flag or a "
                "build year"
            ) from exc
        ensure_success(result, provider=self.provider_id)
        return await asyncio.to_thread(_vessels, result.text)

    async def _country(self, asked: str) -> str:
        """The register's name of a flag. An unknown one would read as a fleet of no vessels."""
        result = await self._http.get(
            SEARCH_URL, allowed_hosts=_ALLOWED_HOSTS, timeout_seconds=_TIMEOUT_SECONDS
        )
        ensure_success(result, provider=self.provider_id)
        menu = re.search(r'(?s)<select[^>]*name="DropDownListFlag".*?</select>', result.text)
        names = re.findall(r"<option[^>]*>([^<]+)</option>", menu[0]) if menu else []
        if len(names) < 2:
            raise UpstreamError("The Coast Guard search page lists no flags")
        flags: list[str] = [html.unescape(name).strip() for name in names[1:]]
        found = [flag for flag in flags if flag.casefold() == asked.casefold()]
        found = found or [flag for flag in flags if _plain(asked) in _plain(flag)]
        if len(found) != 1:
            near = f" Choose one of: {', '.join(found[:20])}" if found else ""
            raise InvalidOptions(f"The register has no flag {asked!r}.{near}")
        return found[0]

    async def _search(self, options: VesselSearchInput) -> AdapterResult:
        services = _services(options.service)
        flag = _COUNTRIES.get((options.flag or "").upper(), (options.flag or "").upper())
        # One kind of service is asked for. Several are, unless the name already narrows it.
        named = bool(options.vessel_name or options.official_number)
        kinds = services if len(services) == 1 or (services and not named) else [""]
        rows = [row for kind in kinds for row in await self._ask(options, flag, kind)]
        replies = len(kinds)
        if not rows and flag and (known := await self._country(flag)) != flag:
            rows = [row for kind in kinds for row in await self._ask(options, known, kind)]
            replies += len(kinds)
        wanted = {_plain(name) for name in services}
        fits = [
            row
            for row in rows
            if (not wanted or _plain(str(row.get("service_type") or "")) in wanted)
            and (not options.active_only or row.get("service_status") == "Active")
        ]
        notes = [_NOTE]
        if options.official_number:
            asked = options.official_number.upper()
            same = [row for row in fits if str(row.get("official_number")).upper() == asked]
            if same:
                fits = same
            elif fits:
                notes.insert(0, "No vessel has exactly this number. These have a longer one.")
        ranks = {str(row["vessel_id"]): 0 for row in fits}
        if options.vessel_name:
            name = WantedName(options.vessel_name)
            letters_only = 0
            for row in fits:
                rank = name.rank(str(row["vessel_name"]))
                if rank is None:
                    letters_only += 1
                    del ranks[str(row["vessel_id"])]
                    continue
                ranks[str(row["vessel_id"])] = rank
                row["name_match"] = name.label(str(row["vessel_name"]))
            fits = [row for row in fits if str(row["vessel_id"]) in ranks]
            if letters_only:
                notes.append(
                    "Vessels left out because their names share only letters or one word: "
                    f"{letters_only:,}."
                )
            if not fits and len(name.words) > 1:
                notes.insert(0, "No vessel holds all these words. Try only the most telling one.")
        fits.sort(
            key=lambda row: (
                ranks[str(row["vessel_id"])],
                row.get("service_status") != "Active",
                str(row["vessel_name"]),
                int(str(row["vessel_id"])),
            )
        )
        if not fits:
            notes.insert(0, "No vessel in the register fits this search.")
        window = fits[options.offset : options.offset + options.limit]
        end = options.offset + len(window)
        kinds_found = Counter(str(row.get("service_type") or "Not given") for row in fits)
        statuses = Counter(str(row.get("service_status") or "Not given") for row in fits)
        return AdapterResult(
            data={
                "vessels": [*window],
                "count": len(window),
                "total": len(fits),
                "has_more_pages": bool(window) and end < len(fits),
                "pages_fetched": replies,
                "vessels_by_status": dict(statuses.most_common()),
                "vessels_by_service": dict(kinds_found.most_common()),
                "note": " ".join(notes),
            },
            source_urls=[SEARCH_URL],
            page=Page(
                next_cursor=str(end) if window and end < len(fits) else None, total=len(fits)
            ),
            primitives=[self._entity(row) for row in window],
            license="U.S. Government public domain (U.S. Coast Guard CGMIX / PSIX)",
            attribution="U.S. Coast Guard, Port State Information Exchange",
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    def _entity(self, vessel: Vessel) -> Entity:
        name = str(vessel["vessel_name"])
        facts = (
            str(vessel.get("service_type") or "Service not given"),
            f"status {vessel.get('service_status') or 'not given'}",
            f"flag {vessel.get('flag') or 'not given'}",
        )
        ids = {"uscg_vessel_id": "vessel_id", "uscg_vin": "official_number"}
        ids |= {"call_sign": "call_sign", "hin": "hin"}
        return Entity(
            id=f"{self.provider_id}:vessel:{vessel['vessel_id']}",
            provider=self.provider_id,
            title=name,
            name=name,
            entity_type="vessel",
            url=SEARCH_URL,
            summary=f"{', '.join(facts)}. The register names no owner.",
            identifiers={key: str(vessel[field]) for key, field in ids.items() if field in vessel},
            attributes=vessel,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [UscgVesselsAdapter(http)]
