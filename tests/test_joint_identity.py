"""Which records describe one business (joint case X2) and where each claim comes from.

Every company, person and number here is invented. The rules under test:

* The order in which records arrive never changes which of them are joined.
* A record that fits two places which do not fit each other joins neither of them, unless one
  of the links is stronger.
* A second listing in one directory is the same origin and no second confirmation.
"""

from __future__ import annotations

import csv
import io
import json
import random
from collections.abc import Callable, Iterable
from html import escape
from itertools import combinations, permutations

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.assessment import assess
from pergamon.associations import canonical_tokens, same_organization_name
from pergamon.company_names import WantedName, fitting
from pergamon.local import Local
from pergamon.objectives import Objective
from pergamon.prospect import _groups, _Listing
from pergamon.prospect_identity import ListingRecord, compare_listings, phone
from pergamon.research import Record, RecordCall
from pergamon.resolution import EntityInput, compare
from pergamon.run import Pick

NAME = "Larkfield Plumbing"
MAIN = "100 Main St, Austin, TX 78701"
WEST = "200 West Ave, Austin, TX 78703"
LOCAL = "(512) 555-0101"
OTHER = "(512) 555-0102"
SITE = "larkfield.example"


def listing(ref: str, name: str = NAME, **facts: str) -> _Listing:
    provider = ref.partition(":")[0]
    record = Record(id=ref, kind="organization", title=name, facts=dict(facts))
    return _Listing(provider, Pick(("allbiz", "bbb", "yellowpages").index(provider), record))


def joined(entries: Iterable[_Listing]) -> set[frozenset[str]]:
    return {frozenset(e.card.record.id for e in site) for site in _groups(entries)}


def every_order(entries: list[_Listing]) -> set[frozenset[str]]:
    """The one answer that every arrival order gives."""
    outcomes = {frozenset(joined(order)) for order in permutations(entries)}
    assert len(outcomes) == 1, "The arrival order changed which listings were joined"
    return set(outcomes.pop())


def sites(*groups: str) -> set[frozenset[str]]:
    return {frozenset(group.split()) for group in groups}


# --------------------------------------------------------------- directory listings


def test_x2_an_incomplete_row_that_fits_two_places_joins_neither() -> None:
    rows = [
        listing("allbiz:main", headquarters=MAIN, phone=LOCAL),
        listing("bbb:west", headquarters=WEST, phone=LOCAL),
        listing("yellowpages:bare", phone=LOCAL),
    ]
    assert every_order(rows) == sites("allbiz:main", "bbb:west", "yellowpages:bare")


@pytest.mark.parametrize("shared", [{"phone": LOCAL}, {"website": SITE, "city": "Austin"}])
def test_x2_a_rival_place_still_counts_once_it_is_joined(shared: dict[str, str]) -> None:
    """More proof for one branch must not hand the bare listing to the other branch."""
    rows = [
        listing("allbiz:bare", **shared),
        listing("yellowpages:main", headquarters=MAIN, **shared),
        listing("yellowpages:west", headquarters=WEST, **shared),
        listing("bbb:main", headquarters=MAIN),
    ]
    apart = sites("allbiz:bare", "yellowpages:main bbb:main", "yellowpages:west")
    assert every_order(rows) == apart
    # Without the second branch the bare listing has one place to go to.
    assert every_order(rows[:2]) == sites("allbiz:bare yellowpages:main")


def test_x2_competing_numbers_and_places_stay_apart_beside_a_true_match() -> None:
    rows = [
        listing("allbiz:main", headquarters=MAIN, phone=LOCAL),
        listing("bbb:main", headquarters="100 Main Street, Austin, TX", phone=LOCAL),
        listing("allbiz:dallas", headquarters="9 Oak Ave, Dallas, TX 75201", phone=OTHER),
        listing("yellowpages:bare"),
    ]
    assert every_order(rows) == sites("allbiz:main bbb:main", "allbiz:dallas", "yellowpages:bare")


def test_x2_a_second_listing_in_one_directory_is_not_a_second_source() -> None:
    rows = [
        listing("bbb:first", headquarters=MAIN, phone=LOCAL),
        listing("bbb:again", headquarters=MAIN, phone=LOCAL),
        listing("allbiz:main", headquarters=MAIN, phone=LOCAL),
    ]
    # The choice between two equal listings follows their IDs and not their order.
    assert every_order(rows) == sites("allbiz:main bbb:again", "bbb:first")
    assert every_order(rows[:2]) == sites("bbb:first", "bbb:again")


def test_x2_a_parent_and_its_two_branches_stay_three_places() -> None:
    rows = [
        listing("allbiz:head", NAME + " Inc", website=SITE, phone=LOCAL, city="Austin"),
        listing("bbb:main", website=SITE, phone=LOCAL, headquarters=MAIN),
        listing("yellowpages:west", website=SITE, phone=LOCAL, headquarters=WEST),
    ]
    assert every_order(rows) == sites("allbiz:head", "bbb:main", "yellowpages:west")


def test_x2_a_street_address_outranks_a_shared_phone() -> None:
    rows = [
        listing("allbiz:main", headquarters=MAIN, phone=LOCAL),
        listing("bbb:phone", phone=LOCAL),
        listing("yellowpages:street", headquarters=MAIN, phone=OTHER),
    ]
    # The phone row fits one of the two joined listings only, so it is not carried along.
    assert every_order(rows) == sites("allbiz:main yellowpages:street", "bbb:phone")


def test_x2_two_equal_links_are_not_broken_by_chance() -> None:
    suites = "100 Main St Ste {}, Austin, TX 78701"
    rows = [
        listing("allbiz:two", headquarters=suites.format(2)),
        listing("bbb:door", headquarters=MAIN),
        listing("yellowpages:three", headquarters=suites.format(3)),
    ]
    assert every_order(rows) == sites("allbiz:two", "bbb:door", "yellowpages:three")


def test_x2_a_second_card_of_one_directory_does_not_undo_a_join() -> None:
    """Two cards at one street address are one place, so a match of either card counts."""
    rows = [
        listing("allbiz:one", headquarters=MAIN, phone=LOCAL),
        listing("allbiz:two", headquarters=MAIN),
        listing("bbb:phone", phone=LOCAL),
        listing("yellowpages:phone", phone=LOCAL),
    ]
    assert every_order(rows) == sites("allbiz:one bbb:phone yellowpages:phone", "allbiz:two")


def test_x2_the_card_that_matches_speaks_for_its_place() -> None:
    fuller = {"website": SITE, "city": "Austin", "state": "TX", "country": "US"}
    rows = [
        listing("allbiz:one", headquarters=MAIN, phone=LOCAL),
        listing("allbiz:two", headquarters=MAIN, **fuller),
        listing("bbb:phone", phone=LOCAL),
    ]
    assert every_order(rows) == sites("allbiz:one bbb:phone", "allbiz:two")


def test_x2_two_cards_at_one_door_do_not_link_two_other_places() -> None:
    rows = [
        listing("allbiz:one", headquarters=MAIN, phone=LOCAL),
        listing("allbiz:two", headquarters=MAIN, phone=OTHER),
        listing("bbb:first", phone=LOCAL),
        listing("yellowpages:second", phone=OTHER),
    ]
    assert every_order(rows) == sites("allbiz:one", "allbiz:two", "bbb:first", "yellowpages:second")
    # A card that contradicts one of the two cards joins neither.
    rows = [
        listing("allbiz:one", headquarters=MAIN, phone=LOCAL),
        listing("allbiz:two", headquarters="100 Main St Ste 2, Austin, TX 78701"),
        listing("bbb:three", headquarters="100 Main St Ste 3, Austin, TX", phone=LOCAL),
    ]
    assert every_order(rows) == sites("allbiz:one", "allbiz:two", "bbb:three")


_VALUES: dict[str, tuple[str | None, ...]] = {
    "headquarters": (None, MAIN, "100 Main St Ste 2, Austin, TX", WEST, "9 Oak Ave, Dallas, TX"),
    "phone": (None, LOCAL, OTHER, "800-555-0100", "555-0101"),
    "website": (None, SITE, "https://www.larkfield.example/austin", "facebook.com/larkfield"),
    "state": (None, "TX", "Texas"),
    "country": (None, "US"),
}


def test_x2_no_mix_of_listings_depends_on_its_order() -> None:
    chance = random.Random(20260)
    joins = 0
    for _ in range(250):
        rows = [
            listing(
                f"{chance.choice(('allbiz', 'bbb', 'yellowpages'))}:{number}",
                chance.choice((NAME, NAME + " LLC", "Larkfield")),
                **{k: v for k, vs in _VALUES.items() if (v := chance.choice(vs)) is not None},
            )
            for number in range(4)
        ]
        by_id = {row.card.record.id: row for row in rows}
        for site in every_order(rows):
            for a, b in combinations(sorted(site), 2):
                joins += 1
                assert a.partition(":")[0] != b.partition(":")[0]
                assert _fits(by_id[a], by_id[b])
    assert joins > 20


def _record(entry: _Listing) -> ListingRecord:
    facts = entry.card.record.facts
    return ListingRecord.model_validate(
        {
            "name": entry.card.record.title,
            "address": facts.get("headquarters"),
            **{k: facts.get(k) for k in ("phone", "website", "city", "state", "country")},
        }
    )


def _fits(left: _Listing, right: _Listing) -> bool:
    return compare_listings(_record(left), _record(right)).status == "match"


# --------------------------------------------------------------- pairs of listings


@pytest.mark.parametrize(
    ("left", "right", "status"),
    [
        # The same country is no place in common for one website.
        (
            {"website": SITE, "city": "Austin", "state": "TX", "country": "US"},
            {"website": SITE, "country": "US"},
            "unresolved",
        ),
        ({"website": SITE, "country": "US"}, {"website": SITE, "country": "US"}, "unresolved"),
        ({"website": SITE, "city": "Austin"}, {"website": SITE, "city": "Austin"}, "match"),
        # A number without its area code exists in every area.
        ({"phone": "555-0101", "city": "Austin"}, {"phone": "555-0101"}, "unresolved"),
        ({"phone": "555-0101", "city": "Austin"}, {"phone": "5550101", "city": "Austin"}, "match"),
        ({"phone": "000-000-0000"}, {"phone": "0000000000"}, "unresolved"),
        ({"phone": "888-555-0100"}, {"phone": "+1 888 555 0100"}, "unresolved"),
        # Two sites of one firm share the number of the head office.
        ({"phone": LOCAL, "address": MAIN}, {"phone": LOCAL, "address": WEST}, "different"),
    ],
)
def test_x2_what_a_shared_value_can_prove(
    left: dict[str, str], right: dict[str, str], status: str
) -> None:
    pair = ListingRecord(name=NAME, **left), ListingRecord(name=NAME, **right)
    assert compare_listings(*pair).status == compare_listings(*pair[::-1]).status == status


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("West Virginia", "Virginia", False),
        ("West Virginia", "WV", True),
        ("Washington, DC", "Washington", False),
        ("Washington, DC", "District of Columbia", True),
        ("New Mexico", "Mexico", False),
        ("New Mexico, United States", "NM", True),
        ("Mato Grosso do Sul, Brazil", "Mato Grosso, Brazil", False),
    ],
)
def test_x2_a_state_inside_the_name_of_another_is_another_place(
    left: str, right: str, same: bool
) -> None:
    listings = [ListingRecord(name=NAME, phone=LOCAL, state=state) for state in (left, right)]
    assert compare_listings(*listings).status == ("match" if same else "different")
    operators = [
        EntityInput(name=NAME, address="100 Main St, Lark City", jurisdiction=state)
        for state in (left, right)
    ]
    assert compare(*operators).status == ("match" if same else "unresolved")


@pytest.mark.parametrize(
    "address", ["fb.com/{}", "https://g.page/{}", "bsky.app/profile/{}", "www.dnb.com/profile/{}"]
)
def test_x2_two_pages_on_one_platform_are_no_shared_website(address: str) -> None:
    pair = [
        ListingRecord(name=NAME, website=address.format(one), city="Austin", state="TX")
        for one in ("first", "second")
    ]
    decision = compare_listings(*pair)
    assert decision.status == "unresolved"
    assert "not a firm domain" in decision.reason


def test_a_placeholder_is_not_a_phone_number() -> None:
    assert phone("(999) 999-9999") is None and phone("000-000-0000") is None
    assert phone(LOCAL) == "5125550101"


# --------------------------------------------------------------- legal operators


@pytest.mark.parametrize(
    ("case", "left", "right", "status"),
    [
        (
            "conflicting stable IDs beat one name and address",
            {"identifiers": {"usdot": "1234567"}},
            {"identifiers": {"usdot": "7654321"}},
            "different",
        ),
        ("a recycled name at another address", {}, {"address": WEST}, "unresolved"),
        ("a trade name", {}, {"name": "Lark Drains"}, "unresolved"),
        (
            "firms at the address of one registered agent",
            {"name": "Larkfield Plumbing LLC"},
            {"name": "Birch Bakery LLC"},
            "different",
        ),
        ("a subsidiary", {}, {"name": "Larkfield Plumbing Services LLC"}, "unresolved"),
        ("a branch without an ID", {}, {"address": "9 Oak Ave, Dallas, TX 75201"}, "unresolved"),
        ("an incomplete row", {}, {"address": None}, "unresolved"),
        (
            "one ID at two addresses",
            {"identifiers": {"ein": "12-3456789"}},
            {"identifiers": {"ein": "123456789"}, "address": WEST},
            "match",
        ),
        (
            "one ID with two legal names",
            {"name": "Larkfield LLC", "identifiers": {"ein": "12-3456789"}},
            {"name": "Birch LLC", "identifiers": {"ein": "12-3456789"}},
            "unresolved",
        ),
        ("a true duplicate", {}, {"address": "100 Main Street, Austin, Texas"}, "match"),
    ],
)
def test_x2_operators_are_compared_the_same_both_ways(
    case: str, left: dict[str, object], right: dict[str, object], status: str
) -> None:
    pair = [
        EntityInput.model_validate({"name": NAME, "address": MAIN, **one}) for one in (left, right)
    ]
    first, second = compare(*pair), compare(*pair[::-1])
    assert (first.status, second.status) == (status, status), case
    assert first.reason == second.reason


# --------------------------------------------------------------- names


@pytest.mark.parametrize(
    ("left", "right", "same"),
    [
        ("Peña Roofing", "Pena Roofing LLC", True),
        ("Larkfield, L.L.C.", "Larkfield LLC", True),
        ("J.B. Lark P.C.", "J B Lark", True),
        ("O'Lark Pools", "O\u2019Lark Pools Inc", True),
        ("Café Lark", "Caf Lark", False),
        ("Mühle", "M Hle", False),
        ("東京 ABC", "大阪 ABC", False),
        ("Lark Field", "Larkfield", False),
        ("Larkfield", "Larkfield Plumbing", False),
        ("LLC", "Inc", False),
    ],
)
def test_names_with_marks_and_dots_compare_by_their_letters(
    left: str, right: str, same: bool
) -> None:
    assert same_organization_name(left, right) is same
    assert same_organization_name(right, left) is same


def test_plain_names_keep_their_tokens() -> None:
    assert canonical_tokens("A & C International Trade, Inc.") == (
        "a", "and", "c", "international", "trade",
    )  # fmt: skip
    assert canonical_tokens("Larkfield.com") == ("larkfield", "com")
    assert canonical_tokens("Vitamin C") == ("vitamin", "c")


def test_the_rank_of_a_name_does_not_depend_on_the_other_rows() -> None:
    names = ["Elm Bros Inc", "Elm Brothers", "Helms Brothers", "Elmer Bros", "Bros of Elm", "Oak"]
    expected = dict(map(reversed, fitting("Elm Bros", names, lambda name: (name,))))
    for order in permutations(names):
        found = fitting("Elm Bros", order, lambda name: (name,))
        assert {name: rank for rank, name in found} == expected
    # Shared letters are no match, and another ending is said to be one.
    assert WantedName("Elm Bros").match("Helms Brothers") is None
    assert WantedName("Elm Inc").match("Elm LLC") == "same_but_ending_or_short_form"


# --------------------------------------------------------------- the workflow itself


class Card(dict[str, str]):
    """One invented listing: provider, slug, name and what the directory prints."""


def _allbiz(cards: list[Card]) -> str:
    rows = "".join(
        f'<li class="s__resultRow"><a class="s__bizName" '
        f'href="https://www.allbiz.com/business/{c["slug"]}">{escape(c["name"])}</a>'
        + (f'<div class="s__addrRow">{c["address"]}</div>' if "address" in c else "")
        + (f'<a class="s__actionBtn">{c["phone"]}</a>' if "phone" in c else "")
        + (f'<a class="s__webLink">{c["website"]}</a>' if "website" in c else "")
        + "</li>"
        for c in cards
    )
    return f'<div class="s__countBand">{len(cards)} Results</div><ul>{rows}</ul>'


def _bbb(cards: list[Card]) -> str:
    return "".join(
        f'<div class="result-card"><h3 class="result-business-name">'
        f'<a href="/us/tx/austin/profile/plumber/{c["slug"]}">{escape(c["name"])}</a></h3>'
        f'<div class="result-business-info"><p>{c.get("address", "")}</p></div>'
        + (f'<a href="tel:1">{c["phone"]}</a>' if "phone" in c else "")
        + "</div>"
        for c in cards
    )


def _yellow(cards: list[Card]) -> str:
    return "".join(
        f'<div class="result"><a class="business-name" href="/austin-tx/mip/{c["slug"]}">'
        f"{escape(c['name'])}</a>"
        + (f'<div class="street-address">{c["address"]}</div>' if "address" in c else "")
        + (f'<div class="phones">{c["phone"]}</div>' if "phone" in c else "")
        + "</div>"
        for c in cards
    )


def _profile(card: Card) -> str:
    street, _, rest = card.get("address", "").partition(", ")
    city, _, region = rest.partition(", ")
    record: dict[str, object] = {
        "@type": "LocalBusiness" if card["provider"] == "allbiz" else "http://x/LocalBusiness",
        "name": card["name"],
        "telephone": card.get("phone"),
        "address": card.get("address")
        if card["provider"] == "allbiz"
        else {
            "streetAddress": street,
            "addressLocality": city,
            "addressRegion": region[:2],
            "postalCode": region[3:],
        },
    }
    if "website" in card:
        record["url"] = card["website"]
    if "person" in card:
        record["employee"] = [{"name": card["person"], "jobTitle": "Owner"}]
    return f'<script type="application/ld+json">{json.dumps(record)}</script>'


def publishers(cards: list[Card]) -> Callable[[httpx.Request], httpx.Response]:
    pages = {"allbiz": _allbiz, "bbb": _bbb, "yellowpages": _yellow}

    def answer(request: httpx.Request) -> httpx.Response:
        provider = request.url.host.split(".")[1]
        held = [card for card in cards if card["provider"] == provider]
        if request.url.path == "/search":
            page = pages[provider](held) if held else "<p>No results found</p>"
        else:
            slug = request.url.path.rstrip("/").rsplit("/", 1)[-1]
            page = next(_profile(card) for card in held if card["slug"] == slug)
        return httpx.Response(200, text=f"<html><body>{page}</body></html>")

    return answer


def card(provider: str, slug: str, name: str = NAME, **printed: str) -> Card:
    return Card(provider=provider, slug=slug, name=name, **printed)


X2_CARDS = [
    card("allbiz", "lark-main", address=MAIN, phone=LOCAL),
    card("bbb", "lark-main-1", address=MAIN, phone=LOCAL, person="Pat Rowan"),
    card("bbb", "lark-main-2", address=MAIN, phone=LOCAL),
    card("yellowpages", "lark-west", address=WEST, phone=LOCAL),
    card("yellowpages", "lark-bare", phone=LOCAL),
    card("allbiz", "lark-dallas", address="9 Oak Ave, Dallas, TX 75201", phone=OTHER),
]


def run_prospect(settings, cards: list[Card], mode: str, limit: int = 10):
    """The agent's answer and the full report with every cited field."""
    query = NAME if mode == "company" else "plumbers"
    inputs = {"query": query, "location": "Austin, TX", "mode": mode}
    with Local(
        settings=settings, transport=httpx.MockTransport(publishers(cards)), resolve_dns=False
    ) as client:
        reply = client.agent(
            {
                "query": "workflow prospect",
                "preview": False,
                "limit": limit,
                "inputs": inputs,
            }
        )
        report = client.run_workflow({"workflow": "prospect", "inputs": inputs, "limit": limit})
        return reply, report


@pytest.mark.parametrize("mode", ["company", "market"])
def test_x2_prospect_joins_the_same_listings_in_every_order(settings, mode: str) -> None:
    outcomes = []
    chance = random.Random(7)
    orders = [X2_CARDS, X2_CARDS[::-1], *(chance.sample(X2_CARDS, 6) for _ in range(4))]
    for cards in orders:
        reply, detail = run_prospect(settings, cards, mode)
        assert reply.status == "partial"
        rows = {row.key: row for row in detail.rows}
        outcomes.append(
            {
                key: (
                    {k: (cell.value, cell.confidence) for k, cell in row.fields.items()},
                    row.gaps,
                    {k: (link.status, link.reason) for k, link in row.links.items()},
                )
                for key, row in rows.items()
            }
        )
        assert reply.result.prospect_totals.multiple_directories == 1
    assert all(one == outcomes[0] for one in outcomes)

    assert set(rows) == {
        "allbiz:lark-main", "bbb:lark-main-2", "yellowpages:lark-west", "yellowpages:lark-bare",
    }  # fmt: skip
    both = rows["allbiz:lark-main"]
    assert both.links["bbb"].status == "match"
    assert both.fields["phone"].confidence == "corroborated"
    assert "identity" not in both.gaps
    # The person stays a claim of the one profile that names her.
    person = both.fields["contact.1.name"]
    assert (person.value, person.confidence) == ("Pat Rowan", "candidate")
    assert person.record_id.startswith("bbb:lark-main-1")
    # The incomplete row borrows no address and says what else it fits.
    bare = rows["yellowpages:lark-bare"]
    assert not [k for k in bare.fields if "headquarters" in k or k in ("address", "city")]
    assert bare.gaps["identity"].startswith("One directory listing only.")
    assert "location" in bare.gaps
    for other in ("allbiz:lark-main", "bbb:lark-main-2", "yellowpages:lark-west"):
        assert other in bare.gaps["other_listings"]
    # A second listing in the same directory is named and not counted as a source.
    again = rows["bbb:lark-main-2"]
    assert again.fields["phone"].confidence == "candidate"
    assert "allbiz:lark-main" in again.gaps["other_listings"]
    assert "no second confirmation" in again.gaps["other_listings"]


@pytest.mark.parametrize("mode", ["company", "market"])
def test_x2_a_small_limit_does_not_hide_the_second_place(settings, mode: str) -> None:
    cards = [
        card("allbiz", "lark-main", address=MAIN, phone=LOCAL),
        card("yellowpages", "lark-bare", phone=LOCAL),
        card("yellowpages", "lark-west", address=WEST, phone=LOCAL),
    ]
    for order in permutations(cards):
        _, detail = run_prospect(settings, list(order), mode, limit=1)
        [row] = detail.rows
        assert not row.links and "identity" in row.gaps
        assert any("search card only" in note for note in detail.coverage.limitations)


def test_x2_every_public_route_says_what_was_kept_apart(settings) -> None:
    reply, report = run_prospect(settings, X2_CARDS, "company")
    notes = {row.key: row.gaps["other_listings"] for row in report.rows}
    assert {row.key: row.flags["other_listings"] for row in reply.result.rows} == notes
    app = create_app(
        settings, http_transport=httpx.MockTransport(publishers(X2_CARDS)), resolve_dns=False
    )
    with TestClient(app) as api:
        inputs = {"query": NAME, "location": "Austin, TX", "mode": "company"}
        body = {"workflow": "prospect", "inputs": inputs, "limit": 10}
        answer = api.post("/v1/workflows/run", json=body).json()
    assert {row["key"]: row["gaps"]["other_listings"] for row in answer["rows"]} == notes


def test_x2_a_clean_pair_has_no_note_about_other_listings(settings) -> None:
    _, detail = run_prospect(settings, X2_CARDS[:2], "company")
    [row] = detail.rows
    assert not {"other_listings", "identity", "location"} & row.gaps.keys()


def test_x2_batch_keeps_each_place_and_its_note(settings, tmp_path) -> None:
    path = tmp_path / "list.csv"
    path.write_text(f'id,name,location\none,{NAME},"Austin, TX"\ntwo,{NAME},"Dallas, TX"\n')
    outcomes = []
    for cards in (X2_CARDS, X2_CARDS[::-1]):
        with Local(
            settings=settings, transport=httpx.MockTransport(publishers(cards)), resolve_dns=False
        ) as client:
            report = client.prospects(path, run=True, limit=10)
        lines = list(csv.DictReader(io.StringIO(report.csv())))
        outcomes.append(
            sorted(
                (one["input_id"], one["prospect_row_key"], one["prospect_headquarters"])
                for one in lines
            )
        )
    assert outcomes[0] == outcomes[1]
    austin = {key: place for who, key, place in outcomes[0] if who == "one"}
    dallas = {key: place for who, key, place in outcomes[0] if who == "two"}
    assert len(austin) == 4 and austin["yellowpages:lark-bare"] == ""
    # A row with no place may be offered for both towns, but never with an address.
    assert dallas["allbiz:lark-dallas"].startswith("9 Oak Ave")
    assert set(dallas) == {"allbiz:lark-dallas", "yellowpages:lark-bare"}
    assert dallas["yellowpages:lark-bare"] == ""


def test_x2_read_records_never_joins_same_name_rows(settings) -> None:
    cards = [c for c in X2_CARDS if c["provider"] == "yellowpages"]
    seen = []
    for order in (cards, cards[::-1]):
        with Local(
            settings=settings, transport=httpx.MockTransport(publishers(order)), resolve_dns=False
        ) as client:
            reply = client.read_records(
                RecordCall(
                    provider="yellowpages",
                    capability="businesses.search",
                    options={"query": NAME, "location": "Austin, TX"},
                )
            )
        [source] = reply.sources
        seen.append({r.id: (r.url, r.facts.get("headquarters")) for r in source.records})
    assert seen[0] == seen[1]
    assert seen[0]["yellowpages:lark-bare"][1] is None
    assert seen[0]["yellowpages:lark-west"][1] == WEST
    assert all(str(url).startswith("https://www.yellowpages.com/") for url, _ in seen[0].values())


# --------------------------------------------------------------- where a claim comes from


def test_a_role_does_not_establish_an_email_or_a_confirmed_company(settings) -> None:
    cards = [
        card("allbiz", "lark-main", address=MAIN, phone=LOCAL, website=SITE),
        card("bbb", "lark-main-1", address=MAIN, phone=LOCAL, person="Pat Rowan"),
    ]
    _, detail = run_prospect(settings, cards, "company")
    goal = Objective(
        kind="person",
        person_name="Pat Rowan",
        company=NAME,
        fields=["person.role", "person.work_email", "organization.website"],
    )
    claims = {claim.field: claim for claim in assess(goal, detail).claims}
    assert claims["person.role"].state == "candidate"
    assert [ref.record_id.partition(":")[0] for ref in claims["person.role"].references] == ["bbb"]
    assert claims["person.work_email"].state == "unresolved"
    assert claims["person.work_email"].references == []
    # The website is the claim of the other directory and stays with it.
    [site] = claims["organization.website"].references
    assert site.record_id == "allbiz:lark-main"


def _claims(report, **goal: object):
    objective = Objective.model_validate(
        {
            "kind": "organization",
            "company": NAME,
            "fields": ["organization.phone", "organization.website"],
            **goal,
        }
    )
    return {claim.field: claim for claim in assess(objective, report).claims}


def test_x4_two_directories_that_disagree_are_both_cited(settings) -> None:
    cards = [
        card("allbiz", "lark-main", address=MAIN, phone=LOCAL),
        card("bbb", "lark-main-1", address=MAIN, phone=OTHER),
    ]
    _, report = run_prospect(settings, cards, "company")
    assert [cell.value for cell in report.rows[0].conflicts["phone"]] == [LOCAL, OTHER]
    claims = _claims(report)
    assert claims["organization.phone"].state == "ambiguous"
    assert [ref.field for ref in claims["organization.phone"].references] == [
        "allbiz.phone",
        "bbb.phone",
    ]
    # A field that nobody prints is still open and cites nothing.
    assert claims["organization.website"].state == "unresolved"
    assert claims["organization.website"].references == []
    record = _claims(report, kind="record", fields=["phone"])["phone"]
    assert record.state == "ambiguous" and len(record.references) == 2


def test_x2_two_places_of_one_name_do_not_support_one_number(settings) -> None:
    cards = [
        card("allbiz", "lark-main", address=MAIN, phone=LOCAL),
        card("bbb", "lark-west", address=WEST, phone=OTHER),
    ]
    for order in (cards, cards[::-1]):
        _, report = run_prospect(settings, order, "company")
        assert len(report.rows) == 2
        claim = _claims(report)["organization.phone"]
        assert claim.state == "ambiguous" and len(claim.references) == 2
    # One number in two spellings is one value, and one listing alone stays a candidate.
    cards[1]["phone"] = "512.555.0101"
    _, report = run_prospect(settings, cards, "company")
    assert _claims(report)["organization.phone"].state == "candidate"


def test_x2_a_known_phone_finds_the_company_beside_another_number(settings) -> None:
    """Another directory prints a second number for the same door. That is no contradiction."""
    far = [
        card("yellowpages", f"far-{n}", address=f"{n} Far Rd, Austin, TX 78745", phone=OTHER)
        for n in range(1, 4)
    ]
    cards = [
        card("allbiz", "lark-1", address=MAIN, phone=LOCAL),
        *far,
        card("yellowpages", "lark-2", address=MAIN, phone="(512) 555-0103"),
    ]
    for limit in (1, 3, 10):
        with Local(
            settings=settings, transport=httpx.MockTransport(publishers(cards)), resolve_dns=False
        ) as client:
            inputs = {"query": NAME, "location": "Austin, TX", "phone": LOCAL}
            report = client.run_workflow({"workflow": "prospect", "inputs": inputs, "limit": limit})
        [found] = report.rows
        assert found.key == "allbiz:lark-1", limit
        assert [fact.value for fact in found.conflicts["phone"]] == [LOCAL, "(512) 555-0103"]


def test_x2_two_pages_of_one_site_builder_do_not_confirm_each_other(settings) -> None:
    sites_held = "https://sites.google.com/view/"
    cards = [
        card("allbiz", "lark-1", address=MAIN, phone=LOCAL, website=sites_held + "larkfield"),
        card("bbb", "lark-2", address=MAIN, phone=LOCAL, website=sites_held + "birch"),
    ]
    _, report = run_prospect(settings, cards, "company")
    [found] = report.rows
    assert [fact.value for fact in found.conflicts["website"]] == [
        sites_held + "larkfield",
        sites_held + "birch",
    ]
