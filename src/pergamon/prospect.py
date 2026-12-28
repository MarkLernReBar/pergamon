"""Bounded US directory discovery, site-level reconciliation and publisher-listed contacts."""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from itertools import combinations, zip_longest
from urllib.parse import urlsplit

from pergamon import prospect_signals
from pergamon.associations import canonical_tokens, same_organization_name, state_code_for_name
from pergamon.errors import InvalidOptions
from pergamon.prospect_identity import (
    Listed,
    ListingRecord,
    _is_platform_host,
    compare_listings,
    host,
    phone,
    site_groups,
)
from pergamon.questions import Fact, Investigation, Link, Row
from pergamon.research import Record, RecordCall
from pergamon.run import Pick, TableRun
from pergamon.workflow_models import Prospect, ProspectInputs, WorkflowReport

_Work = TableRun[WorkflowReport]
_DIRECTORIES = ("allbiz", "bbb", "yellowpages")
_COMPANY_FIELDS = (
    "website",
    "web_page",
    "website_text",
    "website_note",
    "phone",
    "emails",
    "industry",
    "legal_name",
    "employee_range",
    "annual_sales_range",
    "accredited",
    "accreditation_valid_from",
    "complaints_last_3_years",
    "founding_date",
    "years_in_business",
    "categories",
    "rating",
    "review_count",
    "customer_reviews",
    "social_links",
    "hours",
    "naics_codes",
    "founded",
    "accreditation_status",
)
_CONTACT_FIELDS = ("roles", "emails", "phones", "email", "phone", "url")
_EVENTS = {"new_licenses", "moves"}
_OTHERS_SHOWN = 5


def columns(request: Prospect) -> tuple[str, ...]:
    if request.inputs.mode in _EVENTS:
        return prospect_signals.RECORD_COLUMNS
    return (*_COMPANY_FIELDS, "address", "city", "state", "postal_code", "country")


def search_size(request: Prospect) -> int:
    # Promoted cards can precede the named business even when only one result is wanted.
    return request.limit if request.inputs.mode in _EVENTS else max(5, request.limit)


def followup_budget(request: Prospect) -> int:
    if request.inputs.mode in _EVENTS:
        return prospect_signals.OWNER_CALLS
    # A market seed can require two searches by name in addition to three profiles.
    return request.limit * (5 if request.inputs.mode == "market" else 3)


def _search(provider: str, query: str, location: str, size: int) -> RecordCall:
    return RecordCall(
        provider=provider,
        capability="businesses.search",
        options={"query": query, "location": location, "limit": size},
    )


def plan(request: Prospect) -> tuple[list[RecordCall], list[str]]:
    f = request.inputs
    if f.mode in _EVENTS:
        assert f.start_date and f.end_date
        return prospect_signals.calls(
            query=f.query,
            start_date=f.start_date,
            end_date=f.end_date,
            mode=f.mode,
            limit=request.limit,
            page=f.page,
        ), [
            "Read Chicago business owners only by a returned account number. "
            "Use the dated city record as evidence of the license event only."
        ]
    if f.website and not host(f.website):
        raise InvalidOptions("Use the company's business website or domain as the website hint.")
    if f.phone and not phone(f.phone):
        raise InvalidOptions("Use a full business telephone number including the area code.")
    calls = [_search(p, f.query, f.location, search_size(request)) for p in _DIRECTORIES]
    steps = []
    if f.mode == "market":
        steps.append(
            "Select distinct local candidates across directories. Look up each by name "
            "in missing directories. Category results may include adjacent trades."
        )
    steps.append(
        f"Read returned business profiles for up to {request.limit} sites. "
        f"At most {followup_budget(request)} additional directory calls. "
        "Link by site evidence. Keep conflicting values and unconfirmed matches separate."
    )
    return calls, steps


def _text(record: Record, key: str) -> str:
    value = record.facts.get(key)
    return value.strip() if isinstance(value, str) else ""


def _location(record: Record, requested: str) -> bool | None:
    """Explicitly mismatched addresses are excluded. A search filter is not location proof."""
    address = _text(record, "headquarters") or _text(record, "address")
    city, sep, state = requested.casefold().partition(",")
    if re.fullmatch(r"\d{5}", city):
        postal = _text(record, "postal_code")[:5]
        if not postal and (m := re.search(r"\b[A-Z]{2}\W+(\d{5})\b", address)):
            postal = m[1]
        return postal == city if postal else None
    if not sep or len(state.strip()) != 2:
        return None
    found_city, found_state = _text(record, "city"), _text(record, "state")
    if match := re.search(r"(?:^|,)\s*([^,]+),\s*([A-Z]{2})\b", address):
        found_city = found_city or match[1]
        found_state = found_state or match[2]
    if (code := state_code_for_name(found_state)) and code.casefold() != state.strip():
        return False
    if found_city:
        return found_city.casefold().strip() == city.strip()
    return None


def _candidate(record: Record, f: ProspectInputs) -> bool:
    if record.kind != "organization" or _location(record, f.location) is False:
        return False
    if f.mode == "market":
        return True
    terms = canonical_tokens(f.query)
    title = canonical_tokens(record.title)
    return bool(terms) and any(title[i : i + len(terms)] == terms for i in range(len(title)))


@dataclass(frozen=True)
class _Listing:
    provider: str
    card: Pick
    profile: Pick | None = None
    contacts: tuple[Pick, ...] = ()

    @property
    def company(self) -> Pick:
        return self.profile or self.card


def _identity(record: Record) -> ListingRecord:
    return ListingRecord(
        name=record.title,
        website=_text(record, "website"),
        phone=_text(record, "phone"),
        address=_text(record, "headquarters") or _text(record, "address"),
        city=_text(record, "city"),
        state=_text(record, "state"),
        country=_text(record, "country"),
    )


def _compatible(group: list[_Listing], entry: _Listing) -> bool:
    # No transitive joins. A franchise website or a repeated brand alone is insufficient.
    return all(
        a.provider != entry.provider
        and compare_listings(_identity(a.company.record), _identity(entry.company.record)).status
        == "match"
        for a in group
    )


def _groups(entries: Iterable[_Listing]) -> list[list[_Listing]]:
    """One group for each site. The order of the listings decides the order of the groups only."""
    held = list(entries)
    found = site_groups(
        [Listed(e.provider, e.company.record.id, _identity(e.company.record)) for e in held]
    )
    return [
        sorted((held[i] for i in group), key=lambda e: _DIRECTORIES.index(e.provider))
        for group in found
    ]


def _others(sites: list[list[_Listing]]) -> dict[str, str]:
    """For each site the listings that fit it and were still not joined with it."""
    near: dict[str, set[str]] = {}
    for left, right in combinations(sites, 2):
        for a in left:
            for b in right:
                one, other = a.company.record, b.company.record
                if compare_listings(_identity(one), _identity(other)).status == "match":
                    near.setdefault(left[0].company.record.id, set()).add(other.id)
                    near.setdefault(right[0].company.record.id, set()).add(one.id)
    return {
        key: "Listings that fit this one but are kept apart: "
        + ", ".join(sorted(ids)[:_OTHERS_SHOWN])
        + (f" and {len(ids) - _OTHERS_SHOWN} more" if len(ids) > _OTHERS_SHOWN else "")
        + ". They come from the same directory, or not all of them fit each other. "
        "This is no second confirmation."
        for key, ids in near.items()
    }


def _cards(run: _Work, picks: list[Pick], f: ProspectInputs) -> list[_Listing]:
    by_id: dict[str, _Listing] = {}
    for pick in picks:
        if not _candidate(pick.record, f):
            continue
        entry = _Listing(run.report.sources[pick.source].call.provider, pick)
        existing = by_id.get(pick.record.id)
        if not existing or len(pick.record.facts) > len(existing.card.record.facts):
            by_id[pick.record.id] = entry
    return sorted(
        by_id.values(),
        key=lambda x: (
            not same_organization_name(x.card.record.title, f.query),
            _location(x.card.record, f.location) is not True,
            x.card.record.detail is None,
        ),
    )


async def _read(
    run: _Work, calls: list[RecordCall], request: Prospect, size: int
) -> list[list[Pick]]:
    results: list[list[Pick]] = []
    for start in range(0, len(calls), 20):
        results.extend(
            await run.read_many(calls[start : start + 20], size, columns=columns(request))
        )
    return results


async def _expand(run: _Work, request: Prospect, sites: list[list[_Listing]]) -> None:
    """A category search rarely puts the same companies on each directory's first page."""
    calls: list[RecordCall] = []
    targets: list[list[_Listing]] = []
    for site in sites:
        name = site[0].card.record.title.strip()
        if not 2 <= len(name) <= 120:
            continue
        for provider in _DIRECTORIES:
            if all(item.provider != provider for item in site):
                calls.append(_search(provider, name, request.inputs.location, 5))
                targets.append(site)
    occupied = {item.card.record.id for site in sites for item in site}
    for site, picks in zip(targets, await _read(run, calls, request, 5), strict=True):
        matches = [
            e
            for e in _cards(run, picks, request.inputs)
            if e.card.record.id not in occupied and _compatible(site, e)
        ]
        if len(matches) == 1:
            site.append(matches[0])
            occupied.add(matches[0].card.record.id)


async def _profiles(run: _Work, request: Prospect, entries: list[_Listing]) -> list[_Listing]:
    calls: list[RecordCall] = []
    indices: list[int] = []
    for i, entry in enumerate(entries):
        card = entry.card.record
        action = card.detail
        if (
            action
            and action.provider == entry.provider
            and action.capability == "profiles.get"
            and card.url
            and action.options.get("url") == card.url
        ):
            calls.append(RecordCall.model_validate(action.model_dump()))
            indices.append(i)
    for i, picks in zip(indices, await _read(run, calls, request, 20), strict=True):
        e = entries[i]
        card = e.card.record
        if not picks:
            continue
        profile = picks[0]
        org = profile.record
        if (
            org.kind != "organization"
            or org.id != card.id
            or not same_organization_name(org.title, card.title)
        ):
            run.note(
                "A profile did not confirm the selected listing. Its contacts were not used.",
                incomplete=True,
            )
            continue
        people = tuple(
            p
            for p in picks[1:]
            if p.record.kind == "person"
            and p.record.url == org.url
            and isinstance(affiliations := p.record.facts.get("affiliations"), list)
            and org.title in affiliations
        )
        entries[i] = _Listing(e.provider, e.card, profile, people)
    run.report.coverage.investigations["directory_profiles"] = Investigation(
        universe="Distinct selected directory listings",
        considered=len(entries),
        checked=len(indices),
        verified=sum(e.profile is not None for e in entries),
    )
    return [e for e in entries if _location(e.company.record, request.inputs.location) is not False]


def _site(address: str) -> str | None:
    """What tells one website from another. Many firms share the host of a site builder."""
    name = host(address)
    if name is None or not _is_platform_host(name):
        return name
    return name + urlsplit(address if "://" in address else f"//{address}").path.rstrip("/")


def _agrees(key: str, left: Fact, right: Fact) -> bool:
    if left.value == right.value:
        return True
    if isinstance(left.value, str) and isinstance(right.value, str) and key in ("phone", "website"):
        normalize = phone if key == "phone" else _site
        a, b = normalize(left.value), normalize(right.value)
        return bool(a and a == b)
    return False


def _claims(row: Row, site: list[_Listing]) -> None:
    by_field: dict[str, list[Fact]] = {}
    for entry in site:
        fields = entry.company.row().fields
        for key in _COMPANY_FIELDS:
            if key not in fields:
                continue
            value = fields[key].model_copy(update={"confidence": "candidate"})
            if key in (
                "rating",
                "review_count",
                "categories",
                "social_links",
                "hours",
                "emails",
                "industry",
            ):
                row.fields[f"{entry.provider}.{key}"] = value
                if key not in ("emails", "industry"):
                    continue
            by_field.setdefault(key, []).append(value)
    for key, values in by_field.items():
        first = values[0]
        if len(values) > 1:
            if all(_agrees(key, first, v) for v in values[1:]):
                first.confidence = "corroborated"
            elif key == "industry":
                continue
            elif key in (
                "emails",
                "phone",
                "website",
                "legal_name",
                "founding_date",
                "employee_range",
                "annual_sales_range",
            ):
                row.conflicts[key] = values
                continue
        row.fields[key] = first


def _row(site: list[_Listing], f: ProspectInputs) -> Row:
    primary = site[0].company
    fields = primary.row().fields
    row = Row(
        key=primary.record.id,
        fields={k: fields[k] for k in ("title", "url", "headquarters") if k in fields},
    )
    _claims(row, site)
    if len(site) == 1:
        row.gaps["identity"] = "One directory listing only. No second source confirmed the site."
    if not any(_location(e.company.record, f.location) is True for e in site):
        row.gaps["location"] = "The listing does not establish the requested locality."
    if f.mode == "company" and not any(
        same_organization_name(e.company.record.title, f.query) for e in site
    ):
        row.gaps["name"] = (
            "Partial business name. Check this candidate against the intended company."
        )
    n = 0
    for e in site:
        provider = e.provider
        company = e.company.record
        facts = e.company.row().fields
        for name in ("title", "url", "headquarters", "phone", "website"):
            if name in facts:
                row.fields[f"{provider}.{name}"] = facts[name]
        if e.company != primary:
            decision = compare_listings(_identity(primary.record), _identity(company))
            keys = ["title", provider + ".title"]
            for name in ("headquarters", "phone", "website"):
                if name in fields and name in facts:
                    keys.extend((site[0].provider + "." + name, provider + "." + name))
            row.links[provider] = Link(status=decision.status, reason=decision.reason, fields=keys)
        if e.profile is None:
            row.gaps[provider] = (
                "Profile unavailable or not read. Only the search listing is cited."
            )
        clipped = [k for k in company.shortened if k in _COMPANY_FIELDS]
        if clipped:
            row.gaps[provider + ".shortened"] = "Clipped fields: " + ", ".join(clipped)
        for person in e.contacts:
            n += 1
            prefix = f"contact.{n}."
            p = person.row().fields
            row.fields[prefix + "name"] = p["title"].model_copy(update={"confidence": "candidate"})
            for name in _CONTACT_FIELDS:
                if name in p and name not in person.record.shortened:
                    row.fields[prefix + name] = p[name].model_copy(
                        update={"confidence": "candidate"}
                    )
            row.links[prefix + "listing"] = Link(
                status="match",
                reason="Named on the profile. Employment and email ownership are unverified.",
                fields=[provider + ".title", prefix + "name"],
            )
    return row


def _anchors(site: list[_Listing], f: ProspectInputs) -> bool:
    """One listing gives the known phone or website. Another value beside it is no contradiction,
    because one site can print several. It stays in conflicts."""
    for key, hint, normalize in (("phone", f.phone, phone), ("website", f.website, _site)):
        if hint and all(normalize(_text(e.company.record, key)) != normalize(hint) for e in site):
            return False
    return True


async def rows(run: _Work, request: Prospect, groups: list[list[Pick]]) -> list[Row]:
    f = request.inputs
    if f.mode in _EVENTS:
        return await prospect_signals.rows(run, groups)
    cards = [_cards(run, picks, f) for picks in groups]
    everything = [e for batch in cards for e in batch]
    if f.mode == "market":
        mixed = [e for group in zip_longest(*cards) for e in group if e is not None]
        selected = _groups(mixed)[: request.limit]
        await _expand(run, request, selected)
        entries = [e for site in selected for e in site]
    else:
        entries = [e for batch in cards for e in batch[: request.limit]]
    profiles = await _profiles(run, request, entries)
    # A listing that was not selected can still show that another one fits two places.
    chosen = {e.card.record.id for e in entries}
    unread = [e for e in everything if e.card.record.id not in chosen]
    if unread:
        run.note(
            f"{len(unread)} more listings on the search pages were compared by their search card "
            "only. Raise the limit to read their profiles."
        )
    held = _groups([*profiles, *unread])
    others = _others(held)
    sites = [site for site in held if any(e.card.record.id in chosen for e in site)]
    accepted = [site for site in sites if _anchors(site, f)]
    if len(accepted) < len(sites):
        run.note("Listings failing the supplied website or phone check remain in source evidence.")
    accepted.sort(
        key=lambda g: (
            -len(g),
            not any(e.contacts for e in g),
            not any(_text(e.company.record, "phone") for e in g),
        )
    )
    if len(accepted) > request.limit:
        run.note("More candidate locations than requested. Review the source records.")
    if not accepted:
        run.note("No listing confirmed the supplied criteria in the checked directory windows.")
    result = [_row(site, f) for site in accepted[: request.limit]]
    for row in result:
        if note := others.get(row.key):
            row.gaps["other_listings"] = note
    return result
