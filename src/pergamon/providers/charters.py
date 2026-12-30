"""Issuing-state bank charters from two state regulators' own rosters.

The FDIC directory reports an institution's chartering agency and its physical
office state separately. These adapters answer the narrower question of which
state chartered a bank, using the roster the issuing state publishes: the
Washington DFI commercial-bank list and the North Dakota DFI Bank Search.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from html.parser import HTMLParser
from typing import Literal, cast
from urllib.parse import urlsplit

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway, HttpResult, ensure_success
from pergamon.primitive_utils import primitive_id
from pergamon.primitives import Organization, Primitive
from pergamon.providers.base import SourceAdapter

WA_HOST = "dfi.wa.gov"
ND_HOST = "www.nd.gov"
WA_ROSTER_URL = f"https://{WA_HOST}/banks/who-we-regulate/commercial"
ND_ROSTER_URL = f"https://{ND_HOST}/dfi/about-dfi/banks/banks-search"
ND_SCOPE_URL = (
    f"https://{ND_HOST}/dfi/about-dfi/banks-and-trusts/frequently-asked-questions-banks-and-trusts"
)

LICENSE = (
    "State regulator public directory. Check the regulator's licence and terms "
    "before redistribution."
)
WA_ATTRIBUTION = "Washington State Department of Financial Institutions"
ND_ATTRIBUTION = "North Dakota Department of Financial Institutions"

# The Bank Search page lists the institutions ND DFI supervises; the FAQ states
# that the Department only regulates banks and trust companies chartered by it
# and points to Bank Search for the specific institutions it regulates.
ND_SCOPE = (
    "Bank Search lists the banks chartered and supervised by the North Dakota "
    "Department of Financial Institutions"
)

_MAX_ND_PAGES = 3

_VOID_TAGS = frozenset(
    {
        "area",
        "base",
        "br",
        "col",
        "embed",
        "hr",
        "img",
        "input",
        "link",
        "meta",
        "param",
        "source",
        "track",
        "wbr",
    }
)
_BLOCK_TAGS = frozenset({"div", "h1", "h2", "h3", "h4", "li", "ol", "p", "table", "tr", "ul"})
_CITY_STATE = re.compile(
    r"^(?P<city>[^,:]+?),\s*(?P<state>[A-Za-z]{2}|Washington)\s+"
    r"(?P<postal>\d{5}(?:-\d{4})?)$"
)
_HOSTNAME = re.compile(r"^(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,63}$")
_NON_TEXT = re.compile(r"[^0-9a-z]+")


class StateCharterSearchOptions(BaseModel, extra="forbid"):
    state: Literal["WA", "ND"]
    name: str = Field(min_length=2, max_length=180)
    limit: int = Field(default=10, ge=1, le=20)

    @field_validator("name")
    @classmethod
    def _name_has_text(cls, value: str) -> str:
        if not _normalize_name(value):
            raise ValueError("name must contain at least one letter or digit")
        return value


@dataclass(frozen=True, slots=True)
class _Register:
    state: Literal["WA", "ND"]
    state_name: str
    roster_url: str
    host: str
    scope_url: str
    scope: str
    attribution: str


_WA = _Register(
    state="WA",
    state_name="Washington",
    roster_url=WA_ROSTER_URL,
    host=WA_HOST,
    scope_url=WA_ROSTER_URL,
    scope="Official list of Washington State chartered banks published by the "
    "Washington State Department of Financial Institutions",
    attribution=WA_ATTRIBUTION,
)
_ND = _Register(
    state="ND",
    state_name="North Dakota",
    roster_url=ND_ROSTER_URL,
    host=ND_HOST,
    scope_url=ND_SCOPE_URL,
    scope=ND_SCOPE,
    attribution=ND_ATTRIBUTION,
)


@dataclass(frozen=True, slots=True)
class _Entry:
    name: str
    city: str | None
    state_code: str | None
    postal_code: str | None
    street: str | None
    officer: str | None
    phone: str | None
    email: str | None
    website: str | None
    source_url: str


class _Node:
    __slots__ = ("tag", "attrs", "children")

    def __init__(self, tag: str, attrs: dict[str, str | None]) -> None:
        self.tag = tag
        self.attrs = attrs
        self.children: list[_Node | str] = []

    @property
    def classes(self) -> set[str]:
        return set((self.attrs.get("class") or "").split())


class _Tree(HTMLParser):
    """Build the small amount of DOM structure these two rosters need."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = _Node("#document", {})
        self._stack = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = _Node(tag, dict(attrs))
        self._stack[-1].children.append(node)
        if tag not in _VOID_TAGS:
            self._stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self._stack[-1].children.append(_Node(tag, dict(attrs)))

    def handle_endtag(self, tag: str) -> None:
        for index in range(len(self._stack) - 1, 0, -1):
            if self._stack[index].tag == tag:
                del self._stack[index:]
                return

    def handle_data(self, data: str) -> None:
        self._stack[-1].children.append(data)


def _parse_html(text: str) -> _Node:
    tree = _Tree()
    tree.feed(text)
    tree.close()
    return tree.root


def _walk(node: _Node) -> Iterator[_Node]:
    yield node
    for child in node.children:
        if isinstance(child, _Node):
            yield from _walk(child)


def _text(node: _Node) -> str:
    parts: list[str] = []

    def visit(item: _Node | str) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        for child in item.children:
            visit(child)

    visit(node)
    return "".join(parts)


def _squash(value: str) -> str:
    return " ".join(value.split())


def _lines(node: _Node) -> list[str]:
    parts: list[str] = []

    def visit(item: _Node | str) -> None:
        if isinstance(item, str):
            parts.append(item)
            return
        if item.tag == "br":
            parts.append("\n")
            return
        if item.tag in _BLOCK_TAGS and parts and not parts[-1].endswith("\n"):
            parts.append("\n")
        for child in item.children:
            visit(child)
        if item.tag in _BLOCK_TAGS and parts and not parts[-1].endswith("\n"):
            parts.append("\n")

    visit(node)
    return [_squash(line) for line in "".join(parts).split("\n")]


def _normalize_name(value: str) -> str:
    folded = unicodedata.normalize("NFKD", value).casefold()
    return " ".join(_NON_TEXT.sub(" ", folded).split())


_OFFICER_RE = re.compile(
    r"^(?:President(?:\s*(?:&|and)\s*CEO)?|CEO|Chief Executive Officer|Chairman|"
    r"Executive Officer|Manager)\s*:\s*(.+)$",
    re.I,
)
_PHONE_RE = re.compile(r"(?:Primary\s+Phone\s*:\s*)?(\(?\d{3}\)?[-.\s]?\d{3}[-.\s]?\d{4})")


def _city_line_detail(lines: list[str]) -> tuple[int, str, str, str] | None:
    """Return (index, city, state_token, postal) for the first head-office city line."""
    for idx, line in enumerate(lines):
        match = _CITY_STATE.match(line)
        if match is None:
            continue
        return (
            idx,
            match.group("city").strip(),
            match.group("state").casefold(),
            match.group("postal").strip(),
        )
    return None


def _street_line(lines: list[str], city_idx: int, bank_name: str) -> str | None:
    for idx in range(city_idx - 1, -1, -1):
        candidate = lines[idx].strip()
        if not candidate or candidate.casefold() in {bank_name.casefold(), "address:"}:
            continue
        return candidate
    return None


def _officer_line(lines: list[str]) -> str | None:
    for line in lines:
        match = _OFFICER_RE.match(line)
        if match:
            return _squash(match.group(1))
    return None


def _phone_line(lines: list[str]) -> str | None:
    for line in lines:
        if _CITY_STATE.match(line):
            continue
        match = _PHONE_RE.search(line)
        if match:
            return match.group(1).strip()
    return None


def _published_email(node: _Node) -> str | None:
    for candidate in _walk(node):
        if candidate.tag != "a":
            continue
        href = (candidate.attrs.get("href") or "").strip()
        if href.lower().startswith("mailto:"):
            addr = href[7:].split("?", 1)[0].strip()
            if "@" in addr:
                return addr
    return None


def _published_website(node: _Node) -> str | None:
    for candidate in _walk(node):
        if candidate.tag != "a":
            continue
        href = (candidate.attrs.get("href") or "").strip()
        if not href:
            continue
        try:
            parsed = urlsplit(href)
        except ValueError:
            continue
        if parsed.scheme.lower() not in {"http", "https"}:
            continue
        host = (parsed.hostname or "").lower().rstrip(".")
        if _HOSTNAME.match(host) is None:
            continue
        return f"https://{host}"
    return None


def _first(node: _Node, tag: str, class_name: str) -> _Node | None:
    return next(
        (
            candidate
            for candidate in _walk(node)
            if candidate.tag == tag and class_name in candidate.classes
        ),
        None,
    )


def _wa_entries(root: _Node, source_url: str) -> list[_Entry]:
    body = next(
        (
            candidate
            for candidate in _walk(root)
            if candidate.tag == "div" and "field--name-body" in candidate.classes
        ),
        None,
    )
    if body is None:
        raise UpstreamError(
            "Washington DFI roster page no longer contains the published body field"
        )
    entries: list[_Entry] = []
    for paragraph in _walk(body):
        if paragraph.tag != "p":
            continue
        heading = next((item for item in _walk(paragraph) if item.tag == "strong"), None)
        if heading is None:
            continue
        if not any(item.tag == "br" for item in _walk(paragraph)):
            continue
        name = _squash(_text(heading))
        if not name:
            continue
        lines = _lines(paragraph)
        location = _city_line_detail(lines)
        if location is not None and location[2] not in {"wa", "washington"}:
            continue
        street = _street_line(lines, location[0], name) if location is not None else None
        entries.append(
            _Entry(
                name=name,
                city=location[1] if location is not None else None,
                state_code="WA" if location is not None else None,
                postal_code=location[3] if location is not None else None,
                street=street,
                officer=_officer_line(lines),
                phone=_phone_line(lines),
                email=_published_email(paragraph),
                website=_published_website(paragraph),
                source_url=source_url,
            )
        )
    return entries


def _nd_container(root: _Node) -> _Node:
    container = _first(root, "div", "institute-search")
    if container is None:
        raise UpstreamError("North Dakota Bank Search page no longer contains the bank search view")
    has_title_filter = any(
        item.tag == "input" and item.attrs.get("name") == "title" for item in _walk(container)
    )
    if not has_title_filter:
        raise UpstreamError(
            "North Dakota Bank Search page no longer offers an institution-name filter"
        )
    return container


def _nd_entries(container: _Node, source_url: str) -> list[_Entry]:
    view = _first(container, "div", "view-content")
    if view is None:
        if _first(container, "div", "view-grouping") is not None:
            raise UpstreamError("North Dakota Bank Search changed its result list")
        return []
    entries: list[_Entry] = []
    for grouping in view.children:
        if not isinstance(grouping, _Node) or grouping.tag != "div":
            continue
        if "view-grouping" not in grouping.classes:
            continue
        heading = next(
            (
                item
                for item in _walk(grouping)
                if item.tag == "h2" and "visually-hidden" not in item.classes
            ),
            None,
        )
        if heading is None:
            continue
        name = _squash(_text(heading))
        if not name:
            continue
        primary = next(
            (
                item
                for item in _walk(grouping)
                if item is not grouping and item.tag == "div" and "view-grouping" in item.classes
            ),
            None,
        )
        primary_lines = _lines(primary) if primary is not None else []
        location = _city_line_detail(primary_lines) if primary is not None else None
        if location is not None and len(location[2]) != 2:
            location = None
        street = _street_line(primary_lines, location[0], name) if location is not None else None
        entries.append(
            _Entry(
                name=name,
                city=location[1] if location is not None else None,
                state_code=location[2].upper() if location is not None else None,
                postal_code=location[3] if location is not None else None,
                street=street,
                officer=_officer_line(primary_lines),
                phone=_phone_line(primary_lines),
                email=_published_email(primary) if primary is not None else None,
                website=_published_website(primary) if primary is not None else None,
                source_url=source_url,
            )
        )
    if not entries:
        raise UpstreamError("North Dakota Bank Search sent a result list without a readable bank")
    return entries


def _nd_has_next(container: _Node) -> bool:
    pager = _first(container, "nav", "pager")
    if pager is None:
        return False
    return any(item.tag == "a" and (item.attrs.get("rel") or "") == "next" for item in _walk(pager))


class StateChartersAdapter(SourceAdapter):
    provider_id = "us-bank-charters"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"institutions.search"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="State Bank Charters (WA, ND)",
            description=(
                "Look up a bank by exact name in the issuing-state charter roster and "
                "return the regulator's evidence for the state that chartered it."
            ),
            homepage=WA_ROSTER_URL,
            license=LICENSE,
            attribution=f"{WA_ATTRIBUTION}; {ND_ATTRIBUTION}",
            capabilities=(
                CapabilityDescriptor(
                    id="institutions.search",
                    summary=(
                        "Find banks chartered in Washington or North Dakota by exact name, "
                        "with head office, published website, and issuing-state roster."
                    ),
                    input_model=StateCharterSearchOptions,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "institutions.search":
            raise UpstreamError(f"Unsupported capability: {capability_id}")
        search = cast(StateCharterSearchOptions, options)
        if search.state == "WA":
            return await self._search_wa(search)
        return await self._search_nd(search)

    async def _get(
        self, register: _Register, params: dict[str, str | int] | None = None
    ) -> HttpResult:
        result = await self._http.get(
            register.roster_url,
            allowed_hosts=(register.host,),
            params=params,
        )
        ensure_success(result, provider=self.provider_id)
        return result

    async def _search_wa(self, options: StateCharterSearchOptions) -> AdapterResult:
        result = await self._get(_WA)
        entries = _wa_entries(_parse_html(result.text), result.source_url())
        if not entries:
            raise UpstreamError("Washington DFI roster page did not contain any bank entries")
        target = _normalize_name(options.name)
        matches = [entry for entry in entries if _normalize_name(entry.name) == target]
        return self._result(_WA, options, matches, [result.source_url()], result)

    async def _search_nd(self, options: StateCharterSearchOptions) -> AdapterResult:
        target = _normalize_name(options.name)
        matches: list[_Entry] = []
        observed: list[str] = []
        result: HttpResult | None = None
        page = 0
        while True:
            params: dict[str, str | int] = {"title": options.name}
            if page:
                params["page"] = page
            result = await self._get(_ND, params)
            container = _nd_container(_parse_html(result.text))
            entries = _nd_entries(container, result.source_url())
            observed.append(result.source_url())
            matches = [entry for entry in entries if _normalize_name(entry.name) == target]
            if matches:
                break
            if not _nd_has_next(container):
                break
            page += 1
            if page >= _MAX_ND_PAGES:
                raise UpstreamError(
                    "North Dakota Bank Search returned more institution-name result pages "
                    f"than the {_MAX_ND_PAGES}-page lookup limit; use a more specific name"
                )
        if result is None:
            raise UpstreamError("North Dakota Bank Search request was not made")
        return self._result(_ND, options, matches, observed, result)

    def _result(
        self,
        register: _Register,
        options: StateCharterSearchOptions,
        matches: list[_Entry],
        source_urls: list[str],
        result: HttpResult,
    ) -> AdapterResult:
        records: list[dict[str, JsonValue]] = []
        primitives: list[Primitive] = []
        for entry in matches[: options.limit]:
            if entry.city is None or entry.state_code is None:
                raise UpstreamError(
                    f"{register.attribution} roster entry {entry.name!r} has no head-office "
                    "city and state"
                )
            normalized = _normalize_name(entry.name)
            location = f"{entry.city}, {entry.state_code}"
            headquarters = (
                f"{entry.street}, {location} {entry.postal_code}".strip()
                if entry.street
                else location
            )
            extra: dict[str, JsonValue] = {
                k: v
                for k, v in (
                    ("street", entry.street),
                    ("postal_code", entry.postal_code),
                    ("officer", entry.officer),
                    ("phone", entry.phone),
                    ("email", entry.email),
                )
                if v is not None
            }
            records.append(
                {
                    "name": entry.name,
                    "state": register.state,
                    "jurisdiction": register.state_name,
                    "location": {"city": entry.city, "state": entry.state_code},
                    "website": entry.website,
                    "register_url": entry.source_url,
                    **extra,
                }
            )
            primitives.append(
                Organization(
                    id=primitive_id(self.provider_id, register.state, normalized),
                    provider=self.provider_id,
                    title=entry.name,
                    name=entry.name,
                    jurisdiction=register.state_name,
                    headquarters=headquarters,
                    website=entry.website,
                    location=location,
                    url=entry.source_url,
                    identifiers={
                        "state": register.state,
                        "name_normalized": normalized,
                    },
                    attributes={
                        "state": register.state,
                        "state_name": register.state_name,
                        "register_url": entry.source_url,
                        **extra,
                    },
                )
            )
        return AdapterResult(
            data={
                "state": register.state,
                "state_name": register.state_name,
                "name": options.name,
                "institutions": records,
                "count": len(records),
                "total": len(matches),
                "register": {
                    "url": register.roster_url,
                    "scope": register.scope,
                    "scope_url": register.scope_url,
                },
            },
            source_urls=source_urls,
            upstream_status=result.status_code,
            page=Page(total=len(matches)),
            primitives=primitives,
            license=LICENSE,
            attribution=register.attribution,
            cache_ttl_seconds=86_400,
        )


def build_adapters(http: HttpGateway) -> list[SourceAdapter]:
    return [StateChartersAdapter(http)]
