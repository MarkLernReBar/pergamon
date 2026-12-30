"""When a web address was registered, from the registry that runs its ending.

Registries answer over RDAP, the successor to WHOIS. Each ending has its own registry, so
`_REGISTRIES` is a fixed table of hosts that were checked with real lookups. The .com and .net
registry publishes the registrar but never the owner.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import UTC, date, datetime
from urllib.parse import unquote, urlsplit

import idna
from pydantic import BaseModel, ConfigDict, Field, JsonValue

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway, ensure_success
from pergamon.primitives import Entity
from pergamon.providers.base import SourceAdapter
from pergamon.providers.utils import as_list, as_object

# An ending belongs here only if names are registered directly under it, as in acme.com. One such
# as .uk also needs a rule for names like acme.co.uk.
_REGISTRIES = {
    "com": "https://rdap.verisign.com/com/v1/domain/",
    "net": "https://rdap.verisign.com/net/v1/domain/",
}
ALLOWED_HOSTS = tuple(sorted({urlsplit(url).netloc for url in _REGISTRIES.values()}))
_SUFFIXES = tuple(f".{ending}" for ending in _REGISTRIES)
_ENDINGS = " and ".join(_SUFFIXES)
_TERMS = (
    "https://www.verisign.com/domain-names/registration-data-access-protocol/"
    "terms-service/index.xhtml"
)
_CACHE_SECONDS = 3_600

# Words before an address, as in https://, mailto: and site:. No dots, so acme.com:443 stays whole.
_PREFIX = re.compile(r"(?:[a-z][a-z0-9+-]*:/*|//)+", re.IGNORECASE)
_LIST_MARK = re.compile(r"[,;|、]")
_HOST = re.compile(r".*\.(?:xn--[a-z0-9-]+|[^\W\d_]{2,})")
_LABEL = re.compile(r"(?!-)[a-z0-9-]{1,63}(?<!-)")

_LOCKED = "This is a common safety lock."
_STATUS = {
    "active": "Registered with no locks or pending changes.",
    "inactive": "Registered, but no name servers are set, so a website or email cannot work.",
    "add period": "Registered within the last few days.",
    "auto renew period": (
        "The expiry date passed and the registry renewed the name by itself. "
        "The holder may still let it go."
    ),
    "renew period": "Renewed within the last few days.",
    "transfer period": "Moved to a new registrar within the last few days.",
    "redemption period": "The registrar deleted the name. The holder can still get it back.",
    "pending create": "The registration is being processed.",
    # Sent with "redemption period" while the holder can still recover the name, and alone after.
    "pending delete": (
        "The registrar deleted the name. "
        "The registry will release it unless the holder gets it back first."
    ),
    "pending renew": "A renewal is being processed.",
    "pending restore": "The holder asked to get a deleted name back.",
    "pending transfer": "A move to another registrar is being processed.",
    "pending update": "A change is being processed.",
    "client hold": "The registrar switched the name off, so a website or email cannot work.",
    "server hold": "The registry switched the name off, so a website or email cannot work.",
    "client delete prohibited": f"The registrar blocks deletion. {_LOCKED}",
    "client renew prohibited": "The registrar blocks renewal.",
    "client transfer prohibited": f"The registrar blocks moves to another registrar. {_LOCKED}",
    "client update prohibited": f"The registrar blocks changes. {_LOCKED}",
    "server delete prohibited": f"The registry blocks deletion. {_LOCKED}",
    "server renew prohibited": "The registry blocks renewal.",
    "server transfer prohibited": f"The registry blocks moves to another registrar. {_LOCKED}",
    "server update prohibited": f"The registry blocks changes. {_LOCKED}",
}


class DomainGet(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)

    domain: str = Field(
        min_length=1,
        max_length=2_000,
        description=(
            f"One web address ending in {' or '.join(_SUFFIXES)}, "
            "such as acme.com. A full link or an email address also works. "
            "A company name does not."
        ),
    )


def _host(address: str) -> tuple[str, bool, bool]:
    """Return the host in a pasted address, and whether a user and a path came with it."""
    address = re.sub(r"['’]s$", "", address.strip("\"'<>()[]{}“”„‘’«»`*.,;"))
    if address.lower().startswith(("http%3a", "https%3a")):
        address = unquote(address)
    if prefix := _PREFIX.match(address):
        address = address[prefix.end() :]
    host, *rest = re.split(r"[/?#\\]", address, maxsplit=1)
    user, _, host = host.rpartition("@")
    host = re.sub(r":\d*$", "", host)
    try:
        host = idna.uts46_remap(host, std3_rules=False)
    except idna.IDNAError:
        pass
    return host.strip(".!:").lower(), bool(user), bool("".join(rest).strip("/"))


def _addresses(text: str) -> list[tuple[str, bool]]:
    """Find every web address in the text, with or without spaces between them."""
    found = []
    # Full-width punctuation becomes plain. A Markdown link splits into its text and its target.
    for token in re.split(r"\s+|\]\(", unicodedata.normalize("NFKC", text)):
        in_link = False
        for part in _LIST_MARK.split(token):
            host, user, path = _host(part)
            # A link may hold commas, so what follows one counts only if it is clearly an address.
            clear = "://" in part or host.startswith("www.") or host.endswith(_SUFFIXES)
            if _HOST.fullmatch(host) and (clear or not in_link):
                found.append((host, user or path))
            in_link = in_link or path
    return found


def _coded(label: str) -> str:
    """Return the form of a name that the registry stores, or an empty string if it has none."""
    if label.isascii():
        name = label
    else:
        try:
            name = idna.encode(label).decode("ascii")
        except idna.IDNAError:
            # Today's rules refuse symbols, but names such as ☃.net are registered.
            symbol = any(unicodedata.category(char).startswith("S") for char in label)
            name = "xn--" + label.encode("punycode").decode("ascii") if symbol else ""
    return name if _LABEL.fullmatch(name) else ""


def _is_subdomain(label: str) -> bool:
    return bool(label) and all(
        char in "-_*" or unicodedata.category(char)[0] in "LMN" for char in label
    )


def _registered_name(text: str) -> tuple[str, bool]:
    """Reduce what a person pasted to one registered name. Never guess one from a company name."""
    found: dict[str, tuple[str, bool]] = {}
    for host, more in _addresses(text):
        name = ".".join(host.split(".")[-2:])
        more = more or host not in (name, f"www.{name}")
        found[name] = (host, more or found.get(name, ("", False))[1])
    if not found:
        raise InvalidOptions(
            "Give a web address such as acme.com. A company name is not enough to find one."
        )
    if len(found) > 1:
        raise InvalidOptions(f"Look up one web address at a time. Found: {', '.join(found)[:300]}")
    host, more = next(iter(found.values()))
    *subdomains, label, ending = host.split(".")
    if ending not in _REGISTRIES:
        raise InvalidOptions(
            f"This source covers web addresses ending in {_ENDINGS} only. "
            f"It cannot look up {host[:253]}."
        )
    name = _coded(label)
    # Two addresses joined by a stray mark must not pass as one with subdomains.
    if not name or not all(map(_is_subdomain, subdomains)):
        raise InvalidOptions(f"{host[:253]} is not a valid web address. Check the spelling.")
    return f"{name}.{ending}", more


def _unicode_name(domain: str) -> str | None:
    if not domain.startswith("xn--"):
        return None
    try:
        return idna.decode(domain)
    except idna.IDNAError:
        pass
    coded, ending = domain.split(".")
    try:
        label = coded.removeprefix("xn--").encode("ascii").decode("punycode")
    except (ValueError, OverflowError):
        return None
    # Hidden control characters are not worth showing. The coded form is always in "domain".
    return f"{label}.{ending}" if label.isprintable() and _coded(label) == coded else None


def _required(record: dict[str, JsonValue], key: str) -> JsonValue:
    if record.get(key) is None:
        raise UpstreamError(f"The domain registry left out {key}")
    return record[key]


def _objects(value: JsonValue) -> list[dict[str, JsonValue]]:
    return [as_object(item) for item in as_list(value)]


def _with_role(entities: JsonValue, role: str) -> dict[str, JsonValue] | None:
    return next((e for e in _objects(entities) if role in as_list(e.get("roles") or [])), None)


def _card(entity: dict[str, JsonValue], field: str) -> list[JsonValue]:
    """Read one field of a jCard, whose entries are [name, parameters, type, value]."""
    card = as_list(entity.get("vcardArray") or [])
    entries = [as_list(entry) for entry in as_list(card[1])] if len(card) > 1 else []
    values = [str(entry[3]).strip() for entry in entries if len(entry) > 3 and entry[0] == field]
    return [value.removeprefix("tel:") for value in values if value]


def _link(record: dict[str, JsonValue], rel: str) -> JsonValue:
    links = _objects(record.get("links") or [])
    return next((link.get("href") for link in links if link.get("rel") == rel), None) or None


def _day(value: JsonValue, event: str) -> datetime:
    try:
        return datetime.fromisoformat(str(value)).astimezone(UTC)
    except ValueError as exc:
        raise UpstreamError(f"The domain registry sent an unreadable {event} date") from exc


def _years(start: date, end: date) -> int:
    return end.year - start.year - ((end.month, end.day) < (start.month, start.day))


def _row(record: dict[str, JsonValue], domain: str, url: str) -> dict[str, JsonValue]:
    if str(_required(record, "ldhName")).lower().rstrip(".") != domain:
        raise UpstreamError(f"The domain registry answered for a name other than {domain}")
    events = {str(e.get("eventAction")): e for e in _objects(_required(record, "events"))}
    needed = ("registration", "expiration", "last update of RDAP database")
    for event in needed:
        if not events.get(event, {}).get("eventDate"):
            raise UpstreamError(f"The domain registry left out the {event} date")
    created, _, as_of = (_day(events[event]["eventDate"], event) for event in needed)
    registrar = _with_role(_required(record, "entities"), "registrar")
    if registrar is None:
        raise UpstreamError("The domain registry left out the registrar")
    abuse = _with_role(registrar.get("entities") or [], "abuse") or {}
    dnssec = as_object(_required(record, "secureDNS"))
    signed = dnssec.get("delegationSigned")
    return {
        "domain": domain,
        "unicode_name": _unicode_name(domain),
        "created_at": events["registration"]["eventDate"],
        "updated_at": events.get("last changed", {}).get("eventDate"),
        "expires_at": events["expiration"]["eventDate"],
        "age_years": _years(created.date(), as_of.date()),
        "age_days": (as_of.date() - created.date()).days,
        "registrar": {
            "name": next(iter(_card(registrar, "fn")), None),
            "iana_id": next(
                (
                    item.get("identifier")
                    for item in _objects(registrar.get("publicIds") or [])
                    if item.get("type") == "IANA Registrar ID"
                ),
                None,
            ),
            "website": _link(registrar, "about"),
        },
        "abuse_contact": {
            "label": "The registrar's desk for reporting misuse. Not a contact at the company.",
            "phones": _card(abuse, "tel"),
            "emails": _card(abuse, "email"),
        },
        "name_servers": [
            str(_required(server, "ldhName")).lower()
            for server in _objects(record.get("nameservers") or [])
        ],
        "statuses": [
            {"status": status, "meaning": _STATUS.get(str(status))}
            for status in as_list(_required(record, "status"))
        ],
        "dnssec": {"signed": signed, "ds_records": dnssec.get("dsData") or []},
        "events": [
            {"event": event.get("eventAction"), "at": event.get("eventDate")}
            for event in _objects(record["events"])
        ],
        "registry_id": record.get("handle"),
        "registry_record_url": url,
        "registrar_record_url": _link(record, "related"),
    }


class DomainRegistrationAdapter(SourceAdapter):
    provider_id = "domain-registration"

    def __init__(self, http: HttpGateway) -> None:
        self._http = http
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"domains.get"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Domain Registration Records",
            description=(
                f"Check when a web address ending in {_ENDINGS} was registered, when it expires "
                "and which registrar holds it. Use it for single lookups. Do not collect records "
                "in bulk or market to the contacts in them."
            ),
            homepage=(
                "https://www.verisign.com/domain-names/registration-data-access-protocol/"
                "index.xhtml"
            ),
            license=f"Service subject to the registry's Terms of Use: {_TERMS}",
            attribution="Verisign, the registry for .com and .net",
            capabilities=(
                CapabilityDescriptor(
                    id="domains.get",
                    summary=(
                        "Check when a .com or .net domain name was registered, how old it is, when "
                        "it expires and which registrar holds it."
                    ),
                    input_model=DomainGet,
                ),
            ),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        if capability_id != "domains.get" or not isinstance(options, DomainGet):
            raise KeyError(capability_id)
        domain, more = _registered_name(options.domain)
        url = _REGISTRIES[domain.rpartition(".")[2]] + domain
        result = await self._http.get(
            url, allowed_hosts=ALLOWED_HOSTS, headers={"Accept": "application/rdap+json"}
        )
        notes = []
        if more and result.status_code == 200:
            notes.append(
                f"This lookup is for {domain} as a whole. It says nothing about one page, "
                "account, store or mailbox on it, which may belong to someone else."
            )
        if domain.startswith("xn--"):
            notes.append(
                "This name uses letters or symbols outside plain English and may look like "
                "another name."
            )

        rows: list[JsonValue] = []
        primitives: list[Entity] = []
        as_of: JsonValue = None
        # Only the registry's own reply type proves that a name is missing.
        if result.status_code == 404 and "rdap" in (result.header("content-type") or ""):
            notes.insert(
                0,
                f"{domain} is not registered. The registry has no record of it now. The spelling "
                "or the ending may be different, or the name may have lapsed. This does not prove "
                "that a company does not exist.",
            )
        else:
            ensure_success(result, provider=self.provider_id)
            row = _row(as_object(result.json()), domain, url)
            rows.append(row)
            as_of = next(
                event["at"]
                for event in _objects(row["events"])
                if event["event"] == "last update of RDAP database"
            )
            notes.insert(
                0,
                "The age is the age of this registration, not of the company. A company can buy "
                "an old name or register one long before or after it starts. The registry does "
                "not publish the owner, so this does not prove who holds the name. The registry "
                "adds a year when the expiry date passes, so a name its holder has stopped paying "
                "for can still show a later date for some weeks.",
            )
            primitives.append(self._entity(row, domain, url))
        return AdapterResult(
            data={
                "domains": rows,
                "count": len(rows),
                "total": len(rows),
                "searched_domain": domain,
                "registered": bool(rows),
                "as_of": as_of,
                "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "note": " ".join(notes),
            },
            primitives=list(primitives),
            source_urls=[url],
            upstream_status=result.status_code,
            page=Page(total=len(rows)),
            cache_ttl_seconds=_CACHE_SECONDS,
        )

    def _entity(self, row: dict[str, JsonValue], domain: str, url: str) -> Entity:
        registrar = as_object(row["registrar"])
        identifiers = {
            "domain": domain,
            "registry_id": row["registry_id"],
            "registrar_iana_id": registrar["iana_id"],
        }
        updated = row["updated_at"]
        return Entity(
            id=f"{self.provider_id}:{domain}",
            provider=self.provider_id,
            title=domain,
            name=domain,
            entity_type="domain",
            url=url,
            updated_at=_day(updated, "last changed") if updated else None,
            identifiers={key: str(value) for key, value in identifiers.items() if value},
            attributes=row,
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [DomainRegistrationAdapter(http)]
