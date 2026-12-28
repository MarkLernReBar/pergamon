"""Conservative pairwise matching of directory search and profile listings.

``compare_listings`` answers one narrow question: do two directory listings —
typically a search row and a profile page — describe the same physical business
site?  It complements :mod:`pergamon.resolution`, which establishes
legal-operator identity from authoritative registers.  A listing join has no
registers; the only evidence is what publishers print, so the rules are
strictly conservative:

* A match always needs a compatible name plus at least one independent anchor:
  a matching full street address, the same local phone number, or the same
  exact business domain with agreeing locality evidence on both listings.
  Names alone never match, and no anchor overrides a location conflict.
* Comparable names reuse resolution's folding (legal forms, accents and umlaut
  digraphs, connectives, leading articles, ordinals, d/b/a clauses).  Different
  letter sequences are different names.  Directories print legal forms loosely,
  so differing asserted forms over an equal core stay compatible; two asserted
  legal forms over disjoint cores are different businesses, while disjoint
  cores without asserted forms are only ``unresolved``, never a fabricated
  ``different``.
* Websites compare only as exact hosts through :func:`host`: scheme, port,
  credentials, one ``www.`` label and the path are normalized away, and there
  is no substring, suffix or fuzzy host identity.  Hosts on common platforms —
  social networks, maps, marketplaces, review sites, site builders,
  shorteners, and the large business directories themselves — never count as a
  firm domain, so a shared brand URL or directory profile cannot join two
  branches.
* Phones compare only as exact normalized digit strings through :func:`phone`:
  extensions are cut and a leading NANP country code is dropped, so spellings
  of one number agree exactly.  A shared local number supports a join; a
  shared NANP toll-free number does not, because a chain prints the same 800
  number on every branch.  A 7-digit number has no area code and exists in every
  area, so it supports a join only with agreeing locality evidence on both
  listings.  Differing numbers are not a conflict — a site can print several —
  they simply do not support.
* A full street address (house number, street name, locality) agrees only
  through resolution's conservative address parser.  Matching full addresses
  support a join; two parsed-but-different street addresses are different
  sites, down to the unit.  A missing, unparseable, or PO-box address is
  unknown, not a mismatch.
* Explicit locations (city, state and country fields plus any locality parsed
  from the address) must not conflict.  Conflicting explicit locations or
  branches defeat the match even with a shared brand URL.  A location one
  listing omits is unknown and defeats nothing.

:func:`site_groups` applies the same comparison to a whole set of listings.  Its
answer never depends on the order of the listings.  A listing that fits two others
which do not fit each other joins neither of them, unless one of the two links is
stronger, as a street address is stronger than a shared phone number.  That holds too
when one of the two others was already joined with a further listing.  Two listings of
one directory at one street address count as one place there.

``unknown`` is kept apart from ``mismatch`` in every reason.  No network
access, no model calls, no probabilities: every result names the evidence used.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass
from functools import lru_cache
from itertools import combinations
from typing import Literal, NamedTuple
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, field_validator

from pergamon.associations import state_code_for_name
from pergamon.resolution import (
    Resolution,
    _Address,
    _address_relation,
    _canonical_city_tokens,
    _contains_phrase,
    _fold,
    _is_region_key,
    _Jurisdiction,
    _jurisdictions_compatible,
    _Name,
    _parse_address,
    _parse_jurisdiction,
    _parse_name,
)

__all__ = ["Listed", "ListingRecord", "compare_listings", "host", "phone", "site_groups"]


class ListingRecord(BaseModel):
    """One directory listing as printed: a search row or a profile page.

    Every field carries the value as printed; normalization lives in
    :func:`compare_listings`, :func:`host` and :func:`phone`.  Values are
    trimmed, and a blank optional value becomes ``None``.  A blank ``name``
    stays an empty string: it means the row printed no usable name.
    """

    model_config = ConfigDict(extra="forbid")

    name: str
    website: str | None = None
    phone: str | None = None
    address: str | None = None
    city: str | None = None
    state: str | None = None
    country: str | None = None

    @field_validator("name", mode="before")
    @classmethod
    def _trim_name(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("website", "phone", "address", "city", "state", "country", mode="before")
    @classmethod
    def _trim_optional(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip() or None
        return value


# ---------------------------------------------------------------------------
# Websites: exact hosts only
# ---------------------------------------------------------------------------

# Hosts that publish a firm's name without being the firm's own domain: social
# networks, maps, marketplaces, review sites, site builders, shorteners, and
# the large business directories themselves.  A listing whose website points
# at one of these is citing a profile page, so a shared host can never join
# two branches of a brand.  Only well-known platforms are excluded; an
# uncommon host stays eligible, and a small firm can legitimately live on an
# uncommon builder.
_PLATFORM_SUFFIXES: frozenset[str] = frozenset(
    {
        # Social networks
        "facebook.com",
        "fb.com",
        "fb.me",
        "m.me",
        "wa.me",
        "whatsapp.com",
        "instagram.com",
        "instagr.am",
        "linkedin.com",
        "lnkd.in",
        "x.com",
        "twitter.com",
        "tiktok.com",
        "youtube.com",
        "youtu.be",
        "vimeo.com",
        "pinterest.com",
        "reddit.com",
        "nextdoor.com",
        "threads.net",
        "threads.com",
        "bsky.app",
        "snapchat.com",
        # Maps and short links
        "google.com",
        "goo.gl",
        "g.page",
        "g.co",
        "maps.apple.com",
        "mapquest.com",
        "bing.com",
        "waze.com",
        "bit.ly",
        "t.co",
        "tinyurl.com",
        "ow.ly",
        "linktr.ee",
        "calendly.com",
        # Review sites, booking sites and large business directories
        "localsearch.com",
        "local.yahoo.com",
        "allbiz.com",
        "birdeye.com",
        "bizapedia.com",
        "booking.com",
        "brownbook.net",
        "chamberofcommerce.com",
        "clutch.co",
        "crunchbase.com",
        "dnb.com",
        "doordash.com",
        "expedia.com",
        "expertise.com",
        "foursquare.com",
        "grubhub.com",
        "hotfrog.com",
        "merchantcircle.com",
        "opentable.com",
        "resy.com",
        "theknot.com",
        "tripadvisor.ca",
        "tripadvisor.co.uk",
        "tripadvisor.com",
        "ubereats.com",
        "weddingwire.com",
        "yelp.com",
        "yelp.ca",
        "bbb.org",
        "yellowpages.com",
        "yellowpages.ca",
        "yp.com",
        "all.biz",
        "whitepages.com",
        "manta.com",
        "superpages.com",
        "angi.com",
        "angieslist.com",
        "homeadvisor.com",
        "thumbtack.com",
        "houzz.com",
        "porch.com",
        "networx.com",
        "buildzoom.com",
        "trustpilot.com",
        "sitejabber.com",
        "healthgrades.com",
        "zocdoc.com",
        "vitals.com",
        "ratemds.com",
        "avvo.com",
        "justia.com",
        "lawyers.com",
        "martindale.com",
        "findlaw.com",
        "indeed.com",
        "glassdoor.com",
        "ziprecruiter.com",
        # Marketplaces and hosted storefronts / site builders
        "amazon.com",
        "ebay.com",
        "etsy.com",
        "business.site",
        "wixsite.com",
        "weebly.com",
        "godaddysites.com",
        "squarespace.com",
        "wordpress.com",
        "blogspot.com",
        "square.site",
        "squareup.com",
        "myshopify.com",
        "shopify.com",
        "webflow.io",
    }
)

_IPV4 = re.compile(r"\d{1,3}(?:\.\d{1,3}){3}")


def host(value: str) -> str | None:
    """Return the exact host of a printed website value, else ``None``.

    Accepts URLs and bare domains, lowercases the host, and strips the scheme,
    port, credentials, path, trailing dot and one leading ``www.`` label.
    Returns ``None`` for anything that is not a domain: empty or spaced
    values, scheme-only links, ``tel:`` links, single labels, and IP literals.
    There is no substring, suffix or fuzzy matching, and subdomains stay
    distinct from their parent domain.
    """
    candidate = value.strip()
    if not candidate or " " in candidate:
        return None
    if "://" not in candidate:
        candidate = "//" + candidate
    try:
        parsed_hostname = urlparse(candidate).hostname
    except ValueError:
        return None
    if not parsed_hostname:
        return None
    hostname = parsed_hostname.rstrip(".").lower()
    if hostname.startswith("www."):
        hostname = hostname[4:]
    if "." not in hostname or _IPV4.fullmatch(hostname):
        return None
    return hostname


def _is_platform_host(hostname: str) -> bool:
    return any(
        hostname == suffix or hostname.endswith("." + suffix) for suffix in _PLATFORM_SUFFIXES
    )


# ---------------------------------------------------------------------------
# Phones: exact normalized digits only
# ---------------------------------------------------------------------------

# Extensions are cut before digits are read: "ext", "extension", a bare "x"
# between digits, or "#", each optionally followed by "no" and punctuation.
_EXTENSION_MARKER = re.compile(
    r"(?:(?<![a-z])ext(?:ension)?[.:\s-]*(?:no\.?\s*)?|(?<=\d)[\s,(]*x[.\s]*|#\s*)(?=\d)",
    re.IGNORECASE,
)
_TOLL_FREE_AREA_CODES = frozenset({"800", "833", "844", "855", "866", "877", "888"})
_MIN_PHONE_DIGITS = 7
_MAX_PHONE_DIGITS = 15


def phone(value: str) -> str | None:
    """Return the normalized digit string of a printed phone value, else ``None``.

    Extensions are cut, every non-digit is dropped, and a leading NANP country
    code is removed, so spellings of one number agree exactly.  Values with
    fewer than 7 or more than 15 digits are not phones, nor is a 10-digit filler
    such as 000-000-0000.  Spellings that
    normalize to different digit strings never compare equal: there is no
    fuzzy phone identity, and a local national spelling of a foreign number
    does not equal its country-code spelling.
    """
    cut = _EXTENSION_MARKER.search(value)
    if cut is not None:
        value = value[: cut.start()]
    digits = re.sub(r"\D", "", value)
    if len(digits) == 11 and digits.startswith("1"):
        digits = digits[1:]
    if len(digits) == 10 and len(set(digits)) == 1:
        return None
    if _MIN_PHONE_DIGITS <= len(digits) <= _MAX_PHONE_DIGITS:
        return digits
    return None


def _nanp_digits(digits: str) -> str | None:
    """Return the 10-digit NANP form of a normalized number, else ``None``."""
    if len(digits) == 10:
        return digits
    if len(digits) == 11 and digits.startswith("1"):
        return digits[1:]
    return None


def _is_toll_free(digits: str) -> bool:
    nanp = _nanp_digits(digits)
    return nanp is not None and nanp[:3] in _TOLL_FREE_AREA_CODES


# ---------------------------------------------------------------------------
# Profiles
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Profile:
    name: _Name
    phone: str | None
    host: str | None
    address: _Address | None
    cities: frozenset[str]
    jurisdiction: _Jurisdiction


def _canonical_city(raw: str) -> str:
    tokens = _canonical_city_tokens(_fold(raw, ampersand_as_and=False).split())
    if len(tokens) >= 3 and tokens[-1] == "city":
        tokens = tokens[:-1]
    return " ".join(tokens)


def _composed_address(record: ListingRecord) -> str | None:
    """Street line enriched with structured locality fields it does not carry.

    A structured city, state or country field is appended only when its folded
    token sequence is absent from the address text, so an address that already
    names its city is parsed once instead of doubled.
    """
    text = record.address or ""
    # Directory profiles often split the same state into "TX" and "Texas".
    # Appending it again after the ZIP would shift the city into the street.
    state = record.state
    if state and (code := state_code_for_name(state)):
        parsed = _parse_address(text)
        if parsed and parsed.region == f"state:{code.lower()}":
            state = None
    for piece in (record.city, state, record.country):
        if not piece or _contains_phrase(
            _fold(text, ampersand_as_and=False).split(),
            tuple(_fold(piece, ampersand_as_and=False).split()),
        ):
            continue
        text = f"{text}, {piece}" if text else piece
    return text or None


def _profile(record: ListingRecord) -> _Profile:
    return _parsed(
        record.name,
        record.website,
        record.phone,
        record.address,
        record.city,
        record.state,
        record.country,
    )


@lru_cache(maxsize=512)
def _parsed(*printed: str | None) -> _Profile:
    """Parse one listing once, because a set of listings is compared pair by pair."""
    record = ListingRecord.model_validate(
        dict(zip(ListingRecord.model_fields, printed, strict=True))
    )
    address = _parse_address(_composed_address(record))
    cities: set[str] = set()
    if record.city:
        cities.add(_canonical_city(record.city))
    if address is not None and address.city:
        cities.add(_canonical_city(address.city))
    # Country pieces come first so a Brazilian state code parses under the
    # Brazilian register; state and province codes parse without context.
    jurisdiction_pieces = (
        record.country,
        record.state,
        address.country if address is not None else None,
        address.region if address is not None else None,
    )
    jurisdiction_text = " ".join(piece for piece in jurisdiction_pieces if piece)
    return _Profile(
        name=_parse_name(record.name),
        phone=phone(record.phone) if record.phone is not None else None,
        host=host(record.website) if record.website is not None else None,
        address=address,
        cities=frozenset(cities),
        jurisdiction=_parse_jurisdiction(jurisdiction_text),
    )


def _names_compatible(left: _Name, right: _Name) -> bool:
    return bool(set(left.cores) & set(right.cores))


# ---------------------------------------------------------------------------
# Comparison
# ---------------------------------------------------------------------------


def _match(reason: str) -> Resolution:
    return Resolution(status="match", reason=reason)


def _different(reason: str) -> Resolution:
    return Resolution(status="different", reason=reason)


def _unresolved(reason: str) -> Resolution:
    return Resolution(status="unresolved", reason=reason)


def _region_label(record: ListingRecord, profile: _Profile) -> str:
    label = ", ".join(piece for piece in (record.state, record.country) if piece)
    return label or profile.jurisdiction.text


def _city_label(record: ListingRecord, profile: _Profile) -> str:
    if record.city:
        return record.city
    if profile.address is not None and profile.address.city:
        return profile.address.city
    return sorted(profile.cities)[0]


def _location_conflicts(
    left: ListingRecord, right: ListingRecord, lp: _Profile, rp: _Profile
) -> list[str]:
    """Human-facing fragments for every affirmative location conflict."""
    fragments: list[str] = []
    if (
        lp.jurisdiction.keys
        and rp.jurisdiction.keys
        and not _jurisdictions_compatible(lp.jurisdiction, rp.jurisdiction)
    ):
        fragments.append(
            f"state or country '{_region_label(left, lp)}' vs '{_region_label(right, rp)}'"
        )
    if lp.cities and rp.cities and not (lp.cities & rp.cities):
        fragments.append(f"city '{_city_label(left, lp)}' vs '{_city_label(right, rp)}'")
    left_site, right_site = lp.address, rp.address
    if left_site is not None and right_site is not None:
        if _address_relation(left_site, right_site) == "mismatch":
            fragments.append(
                f"street addresses differ ('{left_site.street}' vs '{right_site.street}')"
            )
    return fragments


def _locality_agreement(lp: _Profile, rp: _Profile) -> bool:
    """True when both listings carry explicit locality evidence that agrees.

    One listing's city against the other listing's bare state is not a
    comparable pair, so it does not count: locality evidence must intersect,
    not merely coexist.  A country alone is no locality, because every branch of
    a brand shares it.
    """
    if lp.cities and rp.cities and (lp.cities & rp.cities):
        return True
    if any(_is_region_key(key) for key in lp.jurisdiction.keys & rp.jurisdiction.keys):
        return True
    return _address_relation(lp.address, rp.address) == "match"


def _address_gap(lp: _Profile, rp: _Profile) -> str:
    relation = _address_relation(lp.address, rp.address)
    if relation == "insufficient":
        if lp.address is None and rp.address is None:
            return "neither listing carries a street address"
        if lp.address is None or rp.address is None:
            return "one listing carries no street address"
        return "street addresses are not comparable (missing house number or locality)"
    return ""


def _phone_gap(lp: _Profile, rp: _Profile) -> str:
    if lp.phone is None and rp.phone is None:
        return "no phone number on either listing"
    if lp.phone is None or rp.phone is None:
        return "no phone number on one listing"
    if lp.phone == rp.phone and not _is_toll_free(lp.phone):
        return (
            "the shared phone number has no area code and the listings carry no agreeing "
            "locality evidence"
        )
    if lp.phone == rp.phone:
        return "the shared phone number is toll-free and does not identify a single site"
    return "phone numbers differ (not treated as a conflict)"


def _domain_gap(lp: _Profile, rp: _Profile) -> str:
    if lp.host is None and rp.host is None:
        return "no website on either listing"
    if lp.host is None or rp.host is None:
        return "no website on one listing"
    if lp.host != rp.host:
        return (
            f"hosts differ ('{lp.host}' vs '{rp.host}'; "
            "differing hosts are not treated as a conflict)"
        )
    if _is_platform_host(lp.host):
        return f"the shared host '{lp.host}' is a platform or directory page, not a firm domain"
    return "the shared business domain has no agreeing locality evidence on both listings"


Anchor = Literal["address", "phone", "website"]
# From the strongest link to the weakest. An address names one door. Branches can share the
# phone of a head office, and every branch of a brand shares its website.
_ANCHORS: tuple[Anchor, ...] = ("address", "phone", "website")


def _anchor(lp: _Profile, rp: _Profile) -> Anchor | None:
    """The strongest value that two listings share and that can stand for one site."""
    if _address_relation(lp.address, rp.address) == "match":
        return "address"
    if (
        lp.phone is not None
        and lp.phone == rp.phone
        and not _is_toll_free(lp.phone)
        and (len(lp.phone) > _MIN_PHONE_DIGITS or _locality_agreement(lp, rp))
    ):
        return "phone"
    if (
        lp.host is not None
        and lp.host == rp.host
        and not _is_platform_host(lp.host)
        and _locality_agreement(lp, rp)
    ):
        return "website"
    return None


def compare_listings(left: ListingRecord, right: ListingRecord) -> Resolution:
    """Join two directory listings conservatively; the result names its evidence.

    ``match`` needs a compatible name plus an independent anchor; ``different``
    is reserved for affirmative evidence (a legal-form name conflict or a
    location conflict); everything else is ``unresolved``.  A missing value is
    never reported as a mismatch.
    """
    left_profile = _profile(left)
    right_profile = _profile(right)

    unnamed = [
        label
        for label, profile in (("first", left_profile), ("second", right_profile))
        if not profile.name.cores
    ]
    if unnamed:
        return _unresolved(
            f"no usable business name on the {' and '.join(unnamed)} listing; "
            "a compatible name is required before any site evidence counts"
        )

    conflicts = _location_conflicts(left, right, left_profile, right_profile)
    if conflicts:
        return _different(
            "conflicting explicit locations: "
            + "; ".join(conflicts)
            + " — a branch or location conflict defeats the join even with a "
            "shared brand URL"
        )

    if not _names_compatible(left_profile.name, right_profile.name):
        if left_profile.name.forms and right_profile.name.forms:
            return _different(
                "different business names, both with an asserted legal form: "
                f"'{left.name}' vs '{right.name}'"
            )
        return _unresolved(
            f"the business names do not agree ('{left.name}' vs '{right.name}'); "
            "a join requires compatible names, and differing names without "
            "asserted legal forms are not decided"
        )

    anchor = _anchor(left_profile, right_profile)
    site = left_profile.address
    if anchor == "address" and site is not None:
        place = ", ".join(piece for piece in (site.street, site.city, site.region) if piece)
        return _match(f"compatible names and a matching full site address ({place})")
    if anchor == "phone":
        return _match(f"compatible names and the same local phone number ({left_profile.phone})")
    if anchor == "website":
        return _match(
            f"compatible names, the same exact business domain "
            f"({left_profile.host}) and agreeing locality evidence"
        )

    gaps = [
        gap
        for gap in (
            _address_gap(left_profile, right_profile),
            _phone_gap(left_profile, right_profile),
            _domain_gap(left_profile, right_profile),
        )
        if gap
    ]
    return _unresolved("compatible names but no independent site anchor: " + "; ".join(gaps))


# ---------------------------------------------------------------------------
# A whole set of listings
# ---------------------------------------------------------------------------


class Listed(NamedTuple):
    """One listing with the directory that printed it and its stable ID there."""

    source: str
    id: str
    record: ListingRecord


def site_groups(listings: Sequence[Listed]) -> list[list[int]]:
    """Put the listings of one site together. Returns positions in ``listings``.

    The groups depend on what the listings say and never on their order.  Links are read
    from the strongest kind to the weakest.  Places are joined only when every one of
    them matches every other one.  Where a place links two others that do not match each
    other, none of them is joined at that step.  A place that was joined at an earlier step
    still counts as one of the two others.

    A place is one listing, or all listings of one directory at one street address.  It
    matches another place when one of its listings does and none of them is different.  A
    group holds one listing of each directory, because a second one there has the same
    origin: the one that matches most of the group is kept, then the fuller one, then the
    one with the smaller ID.  The other stays a group of its own.
    """
    links: dict[tuple[int, int], int] = {}
    apart: set[tuple[int, int]] = set()
    for a, b in combinations(range(len(listings)), 2):
        left, right = listings[a].record, listings[b].record
        status = compare_listings(left, right).status
        if status == "different":
            apart |= {(a, b), (b, a)}
        elif status == "match" and (anchor := _anchor(_profile(left), _profile(right))):
            links[a, b] = links[b, a] = _ANCHORS.index(anchor)
    places = _places(listings, links)
    between: dict[tuple[int, int], int] = {}
    for a, b in combinations(range(len(places)), 2):
        pairs = [(one, other) for one in places[a] for other in places[b]]
        ranks = [links[pair] for pair in pairs if pair in links]
        if ranks and not apart.intersection(pairs):
            between[a, b] = between[b, a] = min(ranks)

    def fits(one: Sequence[int], other: Sequence[int], step: int) -> bool:
        found = [between.get((a, b)) for a in one for b in other]
        ranks = [rank for rank in found if rank is not None]
        return len(ranks) == len(found) and min(ranks) <= step

    def rivalled(whole: Sequence[int], step: int) -> bool:
        """A place outside the set fits one member as well as the set does, and not another."""
        linked = {
            other
            for (one, other), rank in between.items()
            if one in whole and other not in whole and rank <= step
        }
        return any((one, other) not in between for one in whole for other in linked)

    def shown(group: Sequence[int]) -> list[int]:
        """One listing of each directory, or nothing when they do not all match."""
        members = [index for place in group for index in places[place]]

        def preference(index: int) -> tuple[int, int, str]:
            listed = listings[index]
            matches = sum(
                (index, other) in links and listings[other].source != listed.source
                for other in members
            )
            return -matches, -len(listed.record.model_dump(exclude_none=True)), listed.id

        best = sorted(members, key=preference, reverse=True)
        kept = sorted({listings[index].source: index for index in best}.values())
        whole = len(kept) > 1 and all(pair in links for pair in combinations(kept, 2))
        return kept if whole else []

    groups = [[place] for place in range(len(places))]
    for step in range(len(_ANCHORS)):
        waiting, result = groups, []
        while waiting:
            linked, waiting = [waiting[0]], waiting[1:]
            for group in linked:  # Grows while it is read, so it ends with every linked group.
                near = [other for other in waiting if fits(group, other, step)]
                linked.extend(near)
                waiting = [other for other in waiting if other not in near]
            whole = [place for group in linked for place in group]
            fit = all(fits(a, b, step) for a, b in combinations(linked, 2))
            if fit and not (len(linked) > 1 and rivalled(whole, step)) and shown(whole):
                result.append(whole)
            else:
                result.extend(linked)
        groups = result
    joined = [kept for group in groups if (kept := shown(group))]
    alone = {*range(len(listings))}.difference(*joined)
    return sorted([*joined, *([index] for index in alone)])


def _places(listings: Sequence[Listed], links: dict[tuple[int, int], int]) -> list[list[int]]:
    """Listings of one directory at one street address together, every other one alone."""
    every = range(len(listings))
    door = _ANCHORS.index("address")
    near = [
        [b for b in every if b == a or (links.get((a, b)) == door and _same_source(listings, a, b))]
        for a in every
    ]
    # A house number without its suite fits two suites that differ. Those stay apart.
    whole = [all(near[b] == near[a] for b in near[a]) for a in every]
    return [near[a] if whole[a] else [a] for a in every if not whole[a] or near[a][0] == a]


def _same_source(listings: Sequence[Listed], a: int, b: int) -> bool:
    return listings[a].source == listings[b].source
