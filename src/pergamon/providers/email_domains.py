"""Sort web and mail domains: free mail, throwaway mail, relays, schools, government or unlisted.

Nine public files on GitHub are downloaded whole and kept in memory. Every lookup then happens on
this machine, so the domains a caller passes are never sent anywhere.

The public suffix list decides where a company's own domain starts. Only lists that say what kind
of service a domain is can name a kind. Two long collected lists hold real companies by mistake, so
a domain found only there is reported as unclear.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import re
import unicodedata
from collections import Counter
from collections.abc import Container, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Annotated, Any, Literal, cast

import idna
from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.config import Settings
from pergamon.contracts import AdapterResult, CapabilityDescriptor, Page, ProviderDescriptor
from pergamon.errors import UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Entity, Primitive
from pergamon.providers.base import SourceAdapter
from pergamon.providers.bulk_files import BulkFile, Memory, read_file

_HOSTS = ("raw.githubusercontent.com",)
_MAX_FILE_BYTES = 20_000_000

Kind = Literal[
    "free",
    "paid_mailbox",
    "internet_provider",
    "disposable",
    "relay",
    "education",
    "government",
    "shared_site",
    "unclear",
    "not_on_any_list",
    "shared_ending",
    "reserved",
    "not_a_domain",
]


@dataclass(frozen=True, slots=True)
class _List:
    name: str
    repository: str
    branch: str
    path: str
    license: str
    # About half of what the file held when this was written. Fewer means a cut-off file.
    fewest: int

    @property
    def raw(self) -> str:
        return f"https://{_HOSTS[0]}/{self.repository}/{self.branch}/{self.path}"

    @property
    def page(self) -> str:
        return f"https://github.com/{self.repository}/blob/{self.branch}/{self.path}"


_LISTS = {
    "public_suffix_list": _List(
        "Public Suffix List",
        "publicsuffix/list",
        "main",
        "public_suffix_list.dat",
        "MPL-2.0",
        5_000,
    ),
    "mail_services": _List(
        "Mail service catalog",
        "disposable/static-disposable-lists",
        "master",
        "mailservices.json",
        "MIT",
        1_400,
    ),
    "site_hosts": _List(
        "Site host catalog",
        "disposable/static-disposable-lists",
        "master",
        "hosting.json",
        "MIT",
        1_300,
    ),
    "disposable_blocklist": _List(
        "Disposable email domains blocklist",
        "disposable-email-domains/disposable-email-domains",
        "main",
        "disposable_email_blocklist.conf",
        "CC0-1.0",
        6_000,
    ),
    "fakefilter": _List(
        "FakeFilter", "7c/fakefilter", "main", "json/data.json", "BSD-3-Clause", 1_000
    ),
    "universities": _List(
        "University domains",
        "Hipo/university-domains-list",
        "master",
        "world_universities_and_domains.json",
        "MIT",
        5_000,
    ),
    "free_or_disposable": _List(
        "Free and disposable email domains",
        "microlinkhq/free-email-domains",
        "master",
        "domains.json",
        "MIT",
        15_000,
    ),
    "collected_disposable": _List(
        "Collected disposable email domains",
        "disposable/disposable-email-domains",
        "master",
        "domains.txt",
        "MIT",
        50_000,
    ),
}
_CHANGELOG = f"https://{_HOSTS[0]}/microlinkhq/free-email-domains/master/CHANGELOG.md"

# Endings a registry sets aside. A word counts anywhere in the ending, as in sp.gov.br, but not
# alone unless listed here, since .ac is also the ending of Ascension Island.
_GOVERNMENT_WORDS = frozenset({"gov", "gob", "gouv", "govt", "gub", "mil"})
_EDUCATION_WORDS = frozenset({"edu", "ac", "sch", "k12", "univ"})
_GOVERNMENT_ENDINGS = frozenset(
    "gov mil gc.ca gv.at gv.ao dni.us nsn.us parliament.nz police.uk nhs.uk riik.ee nic.in mi.th "
    "go.cr go.id go.jp lg.jp go.ke go.kr go.th go.tz go.ug bel.tr pol.tr tsk.tr muni.il idf.il "
    "kommune.no herad.no suohkan.no tjielte.no dep.no stat.no leg.br jus.br mp.br def.br tc.br "
    "gop.pk gos.pk gok.pk gog.pk gkp.pk".split()
)
# Government names that sit right under an open ending, so no rule in the suffix list shows them.
_GOVERNMENT_DOMAINS = frozenset("gov.scot gov.wales gov.je gov.im gov.gg fed.us".split())
_EDUCATION_ENDINGS = frozenset(
    "edu school.nz school.za ed.ao ed.ci ed.cr ed.jp es.kr hs.kr ms.kr sc.kr kg.kr "
    "sc.ke sc.tz sc.ug".split()
)
# Throwaway mail sellers hold many names under these, so the ending alone proves nothing.
_OPEN_ENDINGS = frozenset({"mil.pl", "edu.pl", "edu.kg", "edu.rs"})
_US_STATE = re.compile(r"[a-z]{2}\.us")
_US_COLLEGE = re.compile(r"cc\.[a-z]{2}\.us")
# Names in front of a mail service that hold the same mailboxes. Others may be a staff domain.
_MAIL_FRONTS = frozenset("www mail webmail email smtp imap pop mx m".split())
# A school keeps mailboxes for one person's own use under these names.
_OWN_MAILBOXES = frozenset(
    "alum alumni alumnos alumno post student students stud studenti studenten etu".split()
)
# RFC 2606, RFC 6761, RFC 6762 and RFC 8375.
_RESERVED = re.compile(
    r"(?:.*\.)?(?:example(?:\.(?:com|net|org|edu))?|invalid|localhost|local|test|internal"
    r"|home\.arpa)"
)

_SCHEME = re.compile(r"^(?:(?:https?|ftp)[:/]+|//+)", re.IGNORECASE)
_LABEL = re.compile(r"(?!-)[a-z0-9_-]{1,63}(?<!-)")
_AT = re.compile(r"[@\uff20\ufe6b]|%(?:25)*40|&#(?:0*64|x0*40);|&commat;", re.IGNORECASE)
_INVISIBLE = re.compile("[\u00ad\u200b-\u200f\u2060\ufeff]")
_OPERATOR = re.compile(r"//\s*(.*?)\s*(?::\s*(https?://\S+).*)?$")
_SUBMITTED = re.compile(r"//\s*Submitt?ed by:?\s*(.+)", re.IGNORECASE)
_RELEASE = re.compile(r"^#+ \[?\d+\.\d+\.\d+.*?\((\d{4}-\d{2}-\d{2})\)", re.MULTILINE)

_NOT_A_DOMAIN = "This is not a domain. A domain looks like acme.com."
_PRIVACY = (
    "The lists were downloaded and checked on this machine. No domain you passed was sent anywhere."
)
_LIMITS = (
    "not_on_any_list does not prove a domain belongs to a company or accepts mail. No open list "
    "names every company."
)
_CONTACT = "This may be a person's own name and address."
_ENDINGS = "Some registries do not check who takes a name under a school or government ending."
_PROVIDERS = (
    "Lists describe mail addresses at a domain. The provider's own staff may use the same domain."
)
_DATES = "list_date is blank where the publisher states no date. read_at is the download time."
_SHARED_SITES = (
    "A profile or store page on a shared site reduces to that site. For example "
    "linkedin.com/company/acme gives linkedin.com, not Acme's own domain."
)


class ClassifyDomains(
    BaseModel, extra="forbid", str_strip_whitespace=True, hide_input_in_errors=True
):
    domains: list[Annotated[str, Field(max_length=2_000)]] = Field(
        min_length=1,
        max_length=100,
        description=(
            "1 to 100 domains or web addresses, one per item, such as gmail.com or "
            "https://www.acme.co.uk/contact. Never pass a full email address. Pass only the part "
            "after the @."
        ),
    )

    @field_validator("domains")
    @classmethod
    def _no_addresses(cls, values: list[str]) -> list[str]:
        found = [str(place) for place, value in enumerate(values, 1) if _AT.search(value)]
        if found:
            raise ValueError(
                "Full email addresses are not accepted. Pass only the part after the @, such as "
                "acme.com. For a web address with an @ in it, pass only the site name. "
                f"Items to fix: {', '.join(found)}"
            )
        return values


@dataclass(slots=True)
class _Rule:
    """What the suffix list says about one group of endings."""

    private: bool = False
    operator: str | None = None
    website: str | None = None
    contact: str | None = None


@dataclass(frozen=True, slots=True)
class _Suffix:
    labels: int
    listed: bool = False
    rule: _Rule = field(default_factory=_Rule)


@dataclass(slots=True)
class _Data:
    rules: dict[str, _Rule]
    services: dict[str, dict[str, JsonValue]]
    sites: dict[str, dict[str, Any]]
    blocklist: frozenset[str]
    observed: dict[str, dict[str, JsonValue]]
    schools: dict[str, list[dict[str, JsonValue]]]
    mixed: frozenset[str]
    collected: frozenset[str]
    dates: dict[str, str | None]
    read_at: dict[str, str]
    sizes: dict[str, int]

    def suffix(self, labels: Sequence[str], *, icann_only: bool = False) -> _Suffix:
        """Apply the algorithm at publicsuffix.org/list. An exception beats every other rule."""

        def find(name: str) -> _Rule | None:
            rule = self.rules.get(name)
            return None if rule is None or (icann_only and rule.private) else rule

        count = len(labels)
        for start in range(count):
            if rule := find("!" + ".".join(labels[start:])):
                return _Suffix(count - start - 1, True, rule)
        for start in range(count):
            rule = find(".".join(labels[start:]))
            if rule is None and start + 1 < count:
                rule = find("*." + ".".join(labels[start + 1 :]))
            if rule:
                return _Suffix(count - start, True, rule)
        # The Cook Islands' ck and a few others appear only as *.ck.
        return _Suffix(1, find("*." + labels[-1]) is not None)


def _ascii(name: str) -> str:
    """Return a name as DNS spells it. Only names with letters outside ASCII need converting."""
    if name.isascii():
        return name.lower()
    try:
        return idna.encode(name, uts46=True).decode("ascii").lower()
    except idna.IDNAError:
        # The current standard has no emoji, yet a few registries sell them.
        if not any(char > "\u00ff" and unicodedata.category(char) == "So" for char in name):
            raise
        labels = idna.uts46_remap(name).split(".")
        return ".".join(
            label if label.isascii() else "xn--" + label.encode("punycode").decode("ascii")
            for label in labels
        )


def _unicode(name: str | None) -> str | None:
    if name is None or "xn--" not in name:
        return None
    try:
        return idna.decode(name)
    except idna.IDNAError:
        return None


def _host(value: str) -> tuple[str | None, str]:
    """Return the host in a value, or None and the reason there is none."""
    text = _INVISIBLE.sub("", value).strip(" \t\r\n\"'<>()[],;").replace("\\", "/")
    if not text:
        return None, "This value is blank."
    host = re.split(r"[/?#]", _SCHEME.sub("", text), maxsplit=1)[0]
    host = re.sub(r":\d*$", "", host.strip())
    host = host.removeprefix("*").strip(".")
    if re.search(r"[\s,;]", host):
        return None, "This is not one domain. Pass one web address per item, not a company name."
    try:
        ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        pass
    else:
        return None, "This is a network address, not a domain."
    try:
        host = _ascii(host)
    except idna.IDNAError:
        host = ""
    if not host or len(host) > 253 or not all(map(_LABEL.fullmatch, host.split("."))):
        return None, _NOT_A_DOMAIN
    return host, ""


def _date(seconds: object) -> str | None:
    if not isinstance(seconds, (int, float)) or seconds <= 0:
        return None
    return datetime.fromtimestamp(seconds, UTC).date().isoformat()


def _rules(text: str) -> dict[str, _Rule]:
    private = False
    group: _Rule | None = None
    rules: dict[str, _Rule] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if "===BEGIN PRIVATE DOMAINS===" in line:
            private = True
        elif not line:
            group = None
        elif line.startswith("//"):
            if not private:
                continue
            # The first comment above a group of private endings names who runs them.
            if group is None:
                match = _OPERATOR.match(line)
                name, website = match.groups() if match else (None, None)
                # One group is headed ".pl domains (grandfathered)", which names nobody.
                operator = None if not name or name.startswith(".") else name
                group = _Rule(True, operator, website)
            elif match := _SUBMITTED.match(line):
                group.contact = match[1]
        else:
            rule = line.split()[0]
            mark = "!" if rule.startswith("!") else "*." if rule.startswith("*.") else ""
            group = group or _Rule(private)
            rules[mark + _ascii(rule.removeprefix(mark))] = group
    if "===END PRIVATE DOMAINS===" not in text or not any(rule.private for rule in rules.values()):
        raise ValueError("the end of the file is missing")
    return rules


def _lines(text: str) -> frozenset[str]:
    names = (line.strip() for line in text.splitlines())
    return _names(name for name in names if name and not name.startswith("#"))


def _names(values: Iterable[str]) -> frozenset[str]:
    names = set()
    for value in values:
        try:
            names.add(_ascii(value.strip()))
        except idna.IDNAError:
            continue  # A name DNS cannot hold can never match.
    return frozenset(names)


def _services(raw: Any) -> dict[str, dict[str, JsonValue]]:
    services: dict[str, dict[str, JsonValue]] = {}
    for provider, entry in raw.items():
        if entry["type"] == "reserved":
            continue  # These entries also name test.de, a real publisher.
        service: dict[str, JsonValue] = {
            "provider": provider,
            "service_type": entry["type"],
            "cost": entry.get("costs"),
            "country": entry.get("jurisdiction"),
            "hosted_in": entry.get("hosted"),
            "cloud": entry.get("cloud"),
            "signup_checks": entry.get("signup_verification"),
            "discontinued": entry.get("discontinued"),
            "remark": entry.get("remark"),
            "mail_servers": entry.get("mx_hosts"),
        }
        for key, retired in (("old_hosts", True), ("hosts", False)):
            for name in _names(entry[key] if key == "hosts" else entry.get(key, [])):
                services[name] = service | {"retired_domain": retired}
    return services


# Our name for each optional field of the site host catalog, and the publisher's name.
_SITE_FIELDS = {
    "cost": "costs",
    "country": "jurisdiction",
    "hosted_in": "hosted",
    "cloud": "cloud",
    "allows_own_domain": "custom_domain",
    "open_to_public": "public",
    "signup_checks": "signup_verification",
    "since": "since",
    "closed_year": "until",
    "website": "url",
    "remark": "remark",
    "page_updates": "updates",
    "post_methods": "post_methods",
    "markdown": "markdown",
    "feeds": "feeds",
    "api": "api",
    "ads": "ads",
    "dns_record_types": "record_types",
    "name_server_domains": "ns_suffixes",
    "expire_days": "expire_days",
    "revalidation_days": "revalidation_days",
    "free_hostname_limit": "free_hostname_limit",
}


def _sites(raw: Any) -> dict[str, dict[str, Any]]:
    sites: dict[str, dict[str, Any]] = {}
    for provider, entry in raw.items():
        site = {"provider": provider, "service_type": entry["type"], "status": entry["status"]}
        site |= {ours: entry.get(theirs) for ours, theirs in _SITE_FIELDS.items()}
        if isinstance(site["signup_checks"], str):
            site["signup_checks"] = [site["signup_checks"]]
        for name in _names(entry["hosts"]):
            if name in sites:
                sites[name]["also_listed_under"].append(provider)
            else:
                sites[name] = site | {"also_listed_under": []}
    return sites


def _observed(raw: Any) -> dict[str, dict[str, JsonValue]]:
    return {
        _ascii(name): {
            "throwaway_provider": entry["provider"],
            "first_seen": _date(entry["firstseen"]),
            "last_seen": _date(entry["lastseen"]),
        }
        for name, entry in raw["domains"].items()
    }


def _schools(raw: Any) -> dict[str, list[dict[str, JsonValue]]]:
    schools: dict[str, list[dict[str, JsonValue]]] = {}
    for entry in raw:
        school: dict[str, JsonValue] = {
            "name": entry["name"],
            "country": entry["country"],
            "country_code": entry.get("alpha_two_code"),
            "state": entry.get("state-province"),
            "web_pages": entry.get("web_pages"),
        }
        for name in _names(entry["domains"]):
            schools.setdefault(name, []).append(school)
    return schools


def _parse(files: dict[str, BulkFile], changelog: str) -> _Data:
    dates: dict[str, str | None] = dict.fromkeys(files)
    parsed: dict[str, Any] = {}
    for key, file in files.items():
        source = _LISTS[key]
        try:
            text = file.content.decode("utf-8")
            if key == "public_suffix_list":
                parsed[key] = _rules(text)
            elif not source.path.endswith(".json"):
                parsed[key] = _lines(text)
            else:
                raw = json.loads(text)
                if key == "mail_services":
                    parsed[key] = _services(raw)
                elif key == "site_hosts":
                    parsed[key] = _sites(raw)
                elif key == "fakefilter":
                    parsed[key] = _observed(raw)
                    dates[key] = _date(raw.get("t"))
                elif key == "universities":
                    parsed[key] = _schools(raw)
                else:
                    parsed[key] = _names(raw)
        except KeyError as exc:
            raise UpstreamError(f"{source.name} no longer has the field {exc}.") from exc
        except (ValueError, TypeError, AttributeError) as exc:
            raise UpstreamError(f"{source.name} could not be read: {exc}") from exc
        if len(parsed[key]) < source.fewest:
            raise UpstreamError(
                f"{source.name} holds {len(parsed[key]):,} entries. At least {source.fewest:,} "
                "were expected, so the file looks cut off."
            )
    release = _RELEASE.search(changelog)
    dates["free_or_disposable"] = release[1] if release else None
    return _Data(
        rules=parsed["public_suffix_list"],
        services=parsed["mail_services"],
        sites=parsed["site_hosts"],
        blocklist=parsed["disposable_blocklist"],
        observed=parsed["fakefilter"],
        schools=parsed["universities"],
        mixed=parsed["free_or_disposable"],
        collected=parsed["collected_disposable"],
        dates=dates,
        read_at={key: file.fetched_at.isoformat() for key, file in files.items()},
        sizes={key: len(names) for key, names in parsed.items()},
    )


def _set_aside(suffix: str, registered: str | None, subdomain: str | None) -> Kind | None:
    """Name the kind of body an ending is set aside for."""
    if suffix in _OPEN_ENDINGS:
        return None
    words = set(suffix.split(".")[:-1])
    if (
        suffix in _GOVERNMENT_ENDINGS
        or words & _GOVERNMENT_WORDS
        or registered in _GOVERNMENT_DOMAINS
    ):
        return "government"
    if suffix in _EDUCATION_ENDINGS or words & _EDUCATION_WORDS or _US_COLLEGE.fullmatch(suffix):
        return "education"
    if registered and _US_STATE.fullmatch(suffix):
        # RFC 1480: state.tx.us is a state, ci.dallas.tx.us a city and co.dallas.tx.us a county.
        # New England towns use town.brookline.ma.us.
        place = (subdomain or "").rsplit(".", 1)[-1]
        if registered.startswith("state.") or place in {"ci", "co", "town"}:
            return "government"
    return None


def _walk(host: str, stop: str) -> Iterator[str]:
    """Yield a host, then each parent, down to the domain its owner registered."""
    while True:
        yield host
        if host == stop:
            return
        host = host.partition(".")[2]


def _listed(
    data: _Data, host: str, owned: str, platform: str
) -> tuple[list[dict[str, JsonValue]], dict[str, str]]:
    """Return a row for each list that names the domain, and the name each list holds."""
    rows: list[dict[str, JsonValue]] = []
    hits: dict[str, str] = {}
    lists: tuple[tuple[str, Container[str], str], ...] = (
        ("mail_services", data.services, ""),
        ("site_hosts", data.sites, "site host"),
        ("disposable_blocklist", data.blocklist, "disposable"),
        ("fakefilter", data.observed, "disposable"),
        ("universities", data.schools, "education"),
        ("free_or_disposable", data.mixed, "free or disposable"),
        ("collected_disposable", data.collected, "disposable"),
    )
    for key, members, says in lists:
        names = _walk(host, platform if key == "site_hosts" else owned)
        name = next((name for name in names if name in members), None)
        if name is None:
            continue
        hits[key] = name
        rows.append(
            {
                "list": key,
                "says": says or data.services[name]["service_type"],
                "listed_domain": name,
                "list_date": data.dates[key],
                "read_at": data.read_at[key],
                **(data.observed[name] if key == "fakefilter" else {}),
            }
        )
    return rows, hits


def _service_verdict(
    service: dict[str, Any], host: str, hits: dict[str, str]
) -> tuple[Kind, str, str]:
    listed = hits["mail_services"]
    closed = ""
    if service["discontinued"] or service["retired_domain"]:
        closed = " The service has closed or no longer offers this domain."
    if service["service_type"] == "forwarding":
        # Relays give each customer a name in front, as in acme.relay.example.
        reason = f"{listed} is a mail relay. It hides the address behind it.{closed}"
        return "relay", "yes", reason
    front = host == listed or host.removesuffix(f".{listed}") in _MAIL_FRONTS
    # The mixed list names regional mailboxes such as nyc.rr.com under rr.com.
    if not front and hits.get("free_or_disposable") != host:
        reason = (
            f"Only the parent domain {listed} is listed as a mail service. {host} may be used by "
            f"the provider's own staff.{closed}"
        )
        return "unclear", "not_known", reason
    if service["service_type"] == "isp":
        reason = (
            f"{listed} gives mailboxes to internet or phone customers. The provider's own "
            f"staff may use it too.{closed}"
        )
        return "internet_provider", "likely", reason
    if service["cost"] == "paid":
        return "paid_mailbox", "likely", f"{listed} is a paid mail service.{closed}"
    if service["cost"] is None:
        reason = f"{listed} is a mail service. The list does not say what it costs.{closed}"
        return "unclear", "likely", reason
    return "free", "yes", f"{listed} is a free mail service.{closed}"


def _verdict(
    row: dict[str, Any], hits: dict[str, str], set_aside: Kind | None
) -> tuple[Kind, str, str]:
    """Return the kind, whether mail there is personal, and one plain reason."""
    host, suffix, registered = row["host"], row["public_suffix"], row["registered_domain"]
    if _RESERVED.fullmatch(host):
        reason = "This name is kept for private networks, examples and tests. Nobody owns it."
        return "reserved", "not_known", reason
    if "." not in host:
        reason = f"{host} is only an ending or a name. Pass the full domain, such as acme.com."
        return "shared_ending", "not_known", reason
    for key in ("disposable_blocklist", "fakefilter"):
        if key in hits:
            reason = f"{hits[key]} is listed as throwaway mail by {_LISTS[key].name}."
            return "disposable", "yes", reason
    if row["mail_service"]:
        return _service_verdict(row["mail_service"], host, hits)
    own = _OWN_MAILBOXES & set((row["subdomain"] or "").split("."))
    school = ("not_known", " It may be one person's own mailbox.") if own else ("no", "")
    # India's nic.in holds public universities as well as ministries.
    if row["schools"] and (set_aside != "government" or suffix == "nic.in"):
        reason = f"{hits['universities']} is on the list of university domains.{school[1]}"
        if hits.keys() & {"free_or_disposable", "collected_disposable"}:
            reason += " A list that names throwaway mail holds it too."
        return "education", school[0], reason

    aside = shared = closed = ""
    if set_aside:
        body = "public bodies" if set_aside == "government" else "education"
        aside = f" {host} uses a name or ending set aside for {body}."
    if row["is_private_suffix"]:
        operator = (row["suffix_operator"] or "its operator").rstrip(".")
        shared = f" Many owners share {suffix}."
        if host == f"www.{suffix}":
            shared = f" This is the front page of {suffix}.{shared}"
        if host in {suffix, f"www.{suffix}"}:
            shared += f" The name itself belongs to {operator}."
        else:
            shared += f" {registered} belongs to one of them, not to {operator}."
    site = hits.get("site_hosts")
    # A host's own site is listed under its registered domain or, for github.io, its ending.
    front = host in {site, f"www.{site}"} and site in {registered, suffix}
    if site and row["site_host"]["status"] == "discontinued":
        closed = f" The list says {site} has closed."

    for key, personal, reason in (
        (
            "free_or_disposable",
            "likely",
            "is on a list that mixes free mail, throwaway mail and a few real companies. Check it "
            "before you drop or keep the lead.",
        ),
        (
            "collected_disposable",
            "not_known",
            "is on a long collected list of throwaway mail. That list also names real companies. "
            "Check it before you drop the lead.",
        ),
    ):
        name = hits.get(key)
        # A listed site host says nothing about the customer whose page this is.
        if name and (front or not f".{site}".endswith(f".{name}")):
            return "unclear", "not_known" if aside else personal, f"{name} {reason}{aside}{shared}"
    if set_aside:
        if set_aside == "education":
            return set_aside, school[0], f"{aside}{school[1]}".strip()
        return set_aside, "no", aside.strip()
    if registered is None:
        reason = (
            shared + closed
            if shared
            else (
                f"{host} is an ending that many owners share. Pass the full domain, such as "
                f"acme.{host}."
            )
        )
        return "shared_ending", "not_known", reason.strip()
    if row["is_private_suffix"]:
        return "shared_site" if site else "not_on_any_list", "not_known", (shared + closed).strip()
    if site:
        reason = f"{site} {'hosted' if closed else 'hosts'} sites or pages for many owners.{closed}"
        if not front:
            reason += " This is likely one customer's page, not a domain they registered."
        elif not closed:
            reason += " The domain itself belongs to the host."
        return "shared_site", "not_known", reason
    if not row["ending_is_listed"]:
        reason = f"No known ending matches .{suffix}. Check the spelling."
    else:
        reason = "Not on any list. It may be a company, a public body or a person."
    return "not_on_any_list", "not_known", reason


def _row(data: _Data, value: str) -> dict[str, Any]:
    host, problem = _host(value)
    labels = host.split(".") if host else []
    suffix = data.suffix(labels) if labels else _Suffix(0)
    # An underscore may start a technical name such as _dmarc, but no registry sells one.
    odd = "_" in "".join(labels[-suffix.labels - 1 :]) and not suffix.rule.private
    if odd or (len(labels) == 1 and not suffix.listed and not _RESERVED.fullmatch(host or "")):
        host, problem = None, _NOT_A_DOMAIN
    row: dict[str, Any] = {
        "given": [value],
        "host": host,
        "registered_domain": None,
        "registered_domain_unicode": None,
        "public_suffix": None,
        "subdomain": None,
        "is_private_suffix": None,
        "suffix_operator": None,
        "suffix_operator_website": None,
        "suffix_contact": None,
        "suffix_contact_label": None,
        "platform_domain": None,
        "ending_is_listed": None,
        "kind": "not_a_domain",
        "personal_mail": "not_known",
        "why": problem,
        "mail_service": None,
        "site_host": None,
        "schools": [],
        "listed_in": [],
        "url": None,
    }
    if host is None:
        return row

    def split(size: int) -> tuple[str, str | None, str | None]:
        """Return the ending, the registered domain and what comes before it."""
        cut = len(labels) - size
        return (
            ".".join(labels[cut:]),
            ".".join(labels[cut - 1 :]) if cut else None,
            ".".join(labels[: cut - 1]) or None if cut else None,
        )

    row["public_suffix"], row["registered_domain"], row["subdomain"] = split(suffix.labels)
    row["registered_domain_unicode"] = _unicode(row["registered_domain"])
    row["is_private_suffix"] = suffix.rule.private
    row["suffix_operator"] = suffix.rule.operator
    row["suffix_operator_website"] = suffix.rule.website
    row["suffix_contact"] = suffix.rule.contact
    row["suffix_contact_label"] = _CONTACT if suffix.rule.contact else None
    row["ending_is_listed"] = suffix.listed
    icann = split(data.suffix(labels, icann_only=True).labels)
    owned = platform = row["registered_domain"] or host
    if suffix.rule.private:
        row["platform_domain"] = icann[1]
        platform = row["public_suffix"]
        # www in front of a shared ending is the page of whoever runs it.
        owned = platform if host == f"www.{platform}" else owned
    rows, hits = _listed(data, host, owned, platform)
    row["listed_in"] = rows
    row["mail_service"] = data.services.get(hits.get("mail_services", ""))
    row["site_host"] = data.sites.get(hits.get("site_hosts", ""))
    row["schools"] = data.schools.get(hits.get("universities", ""), [])
    row["kind"], row["personal_mail"], row["why"] = _verdict(row, hits, _set_aside(*icann))
    row["url"] = _LISTS[cast(str, rows[0]["list"]) if rows else "public_suffix_list"].page
    return row


def _classify(data: _Data, values: Sequence[str]) -> list[dict[str, Any]]:
    rows: dict[str, dict[str, Any]] = {}
    for value in values:
        row = _row(data, value)
        key = f"domain:{row['host']}" if row["host"] else f"not-a-domain:{value.lower()}"
        if key in rows:
            rows[key]["given"].append(value)
        else:
            rows[key] = {"id": key} | row
    return list(rows.values())


def _primitive(provider: str, row: dict[str, Any]) -> Primitive:
    name = row["host"] or row["given"][0] or "(blank)"
    identifiers = {
        key: row[field]
        for key, field in (("domain", "registered_domain"), ("host", "host"))
        if row[field]
    }
    return Entity(
        id=row["id"],
        provider=provider,
        title=name,
        summary=row["why"],
        url=row["url"],
        identifiers=identifiers,
        labels=[row["kind"]],
        entity_type="internet_domain" if row["host"] else "not_a_domain",
        name=name,
        attributes={
            "registered_domain": row["registered_domain"],
            "public_suffix": row["public_suffix"],
            "is_private_suffix": row["is_private_suffix"],
            "platform_domain": row["platform_domain"],
            "kind": row["kind"],
            "personal_mail": row["personal_mail"],
            "lists": [entry["list"] for entry in row["listed_in"]],
        },
    )


class EmailDomainLists(SourceAdapter):
    provider_id = "email-domain-lists"
    # Answers hold the domains a caller passed. A shared cache could sit on another machine.
    cacheable = False

    def __init__(self, settings: Settings, http: HttpGateway) -> None:
        self._settings = settings
        self._http = http
        self._memory = Memory()
        super().__init__()

    def primitive_capabilities(self) -> set[str]:
        return {"domains.classify"}

    def describe(self) -> ProviderDescriptor:
        return ProviderDescriptor(
            id=self.provider_id,
            name="Email domain lists",
            description=(
                "Clean a lead list by email domain. Lists on GitHub name free mail, throwaway "
                "mail, relay services and universities. Lookups run on this machine."
            ),
            homepage="https://publicsuffix.org/",
            license=", ".join(f"{source.name} {source.license}" for source in _LISTS.values()),
            attribution=(
                "Mozilla Public Suffix List, disposable (GitHub), disposable-email-domains, "
                "FakeFilter by 7c, Hipo university domains and Microlink free-email-domains"
            ),
            capabilities=(
                CapabilityDescriptor(
                    id="domains.classify",
                    summary=(
                        "Check which emails in a lead list are free such as gmail.com, disposable, "
                        "relay or school addresses, and shorten web addresses for matching. Runs "
                        "on this machine."
                    ),
                    input_model=ClassifyDomains,
                ),
            ),
        )

    async def _file(self, url: str) -> BulkFile:
        return await read_file(
            self._http,
            self._settings,
            provider=self.provider_id,
            url=url,
            allowed_hosts=_HOSTS,
            max_bytes=_MAX_FILE_BYTES,
        )

    async def _load(self) -> _Data:
        *files, changelog = await asyncio.gather(
            *(self._file(source.raw) for source in _LISTS.values()), self._file(_CHANGELOG)
        )
        return await asyncio.to_thread(
            _parse,
            dict(zip(_LISTS, files, strict=True)),
            changelog.content.decode("utf-8", errors="replace"),
        )

    async def execute(
        self, capability_id: str, options: BaseModel, *, request_id: str
    ) -> AdapterResult:
        self.capability(capability_id)
        values = cast(ClassifyDomains, options).domains
        data = await self._memory.remember("lists", self._load)
        rows = _classify(data, values)
        kinds = Counter(row["kind"] for row in rows)
        note = [_PRIVACY, _LIMITS, _PROVIDERS, _ENDINGS, _DATES]
        if any("/" in re.sub(r"^\w+:/*", "", value).rstrip("/") for value in values):
            note.append(_SHARED_SITES)
        return AdapterResult(
            data={
                "domains": cast(JsonValue, rows),
                "count": len(rows),
                "total": len(rows),
                "values_given": len(values),
                "kinds": dict(kinds.most_common()),
                "registered_domains": sorted(
                    {row["registered_domain"] for row in rows if row["registered_domain"]}
                ),
                "note": " ".join(note),
                "lists": [
                    {
                        "list": key,
                        "name": source.name,
                        "entries": data.sizes[key],
                        "list_date": data.dates[key],
                        "read_at": data.read_at[key],
                        "license": source.license,
                        "url": source.page,
                    }
                    for key, source in _LISTS.items()
                ],
            },
            source_urls=[source.raw for source in _LISTS.values()] + [_CHANGELOG],
            page=Page(total=len(rows)),
            primitives=[_primitive(self.provider_id, row) for row in rows],
        )


def build_adapters(settings: Settings, http: HttpGateway) -> list[SourceAdapter]:
    return [EmailDomainLists(settings, http)]
