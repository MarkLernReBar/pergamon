"""Framing verbs and contractions in postal questions; unrequested year disputes on books."""

from __future__ import annotations

import pytest

from pergamon.intent import interpret
from pergamon.intents.holdings import HoldingsRoute, collect
from pergamon.intents.holdings import interpret as interpret_holdings
from pergamon.places import leading_phrase
from pergamon.research import Record
from pergamon.run import Pick

POSTAL_TAIL = (
    " What ZIP code covers the city, and what latitude and longitude does the postal record "
    "give for it?"
)


@pytest.mark.parametrize(
    ("framing", "city", "state"),
    [
        ("I'm posting a parcel to Sitka in Alaska.", "Sitka", "AK"),
        ("We're posting the package to Hilo in Hawaii.", "Hilo", "HI"),
        ("I have to post a parcel to Sitka in Alaska.", "Sitka", "AK"),
        ("I've been posting my letters to Juneau in Alaska.", "Juneau", "AK"),
    ],
)
def test_posting_a_parcel_is_mailing_not_a_job_posting(framing: str, city: str, state: str) -> None:
    route = interpret(framing + POSTAL_TAIL)
    assert route is not None and not route.unsupported and not route.clarify
    (lookup,) = route.calls
    assert (lookup.provider, lookup.capability) == ("zippopotam", "city.postal_codes")
    assert lookup.options == {"country": "US", "state": state, "city": city}


@pytest.mark.parametrize(
    "question",
    [
        "Show me the job posting for a data engineer at Stripe.",
        "Are there any open postings on the Stripe Greenhouse board?",
    ],
)
def test_job_postings_still_route_as_jobs(question: str) -> None:
    route = interpret(question)
    assert route is not None and route.kind == "jobs"


@pytest.mark.parametrize(
    ("clause", "expected"),
    [
        ("I'm posting a parcel to Sitka", None),
        ("We've moved to Sitka", None),
        ("That's the Sitka office", None),
        ("Sitka is on Baranof Island", "Sitka"),
        ("O'Hare Airport opened in 1944", "O'Hare Airport"),
    ],
)
def test_contraction_stem_opens_a_statement_but_a_name_does_not(
    clause: str, expected: str | None
) -> None:
    assert leading_phrase(clause) == expected


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


class Search:
    def __init__(self, catalog: list[Pick], pages: list[Pick]) -> None:
        self.catalog, self.pages, self.remaining = catalog, pages, 6
        self.notes: list[tuple[str, bool]] = []

    async def read_many(self, items: object, size: int, **kwargs: object) -> list[list[Pick]]:
        return [self.catalog]

    async def read(self, item: object, size: int = 10, **kwargs: object) -> list[Pick]:
        return self.pages

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))


CATALOG = Pick(
    1,
    _record(
        "openlibrary:OL9002W",
        "The Closed Loop Brewhouse",
        authors=["Ilse Marchetti"],
        first_publish_year=1974,
        edition_count=2,
    ),
)
PAGE = Pick(
    0,
    _record(
        "reference:The Closed Loop Brewhouse",
        "The Closed Loop Brewhouse",
        summary="The Closed Loop Brewhouse is a 1972 book by Ilse Marchetti about brewing "
        "and waste in the craft trade.",
    ),
)


async def _rows(question: str):
    route = interpret_holdings(question)
    assert isinstance(route, HoldingsRoute)
    run = Search([CATALOG], [PAGE])
    return route, await collect(run, route), run


async def test_year_dispute_is_a_note_when_no_date_was_requested() -> None:
    route, rows, run = await _rows(
        "For the monograph that brought zero-waste brewing into the craft trade, give the "
        "work identifier it carries and its full title as catalogued."
    )
    assert not route.asks_date
    (row,) = rows
    assert row.conflicts == {} and row.gaps == {}
    assert row.fields["first_publish_year"].value == 1974
    assert any("differs" in message and not incomplete for message, incomplete in run.notes)


@pytest.mark.parametrize(
    "ask",
    ["its first publication year", "the year it was published", "when it first appeared"],
)
async def test_year_dispute_stays_a_conflict_when_a_date_was_requested(ask: str) -> None:
    route, rows, _ = await _rows(
        "There's a book that recounts the idea of zero-waste brewing in the craft trade. "
        f"Give the work identifier and {ask}."
    )
    assert route.asks_date
    (row,) = rows
    assert [cell.record_id for cell in row.conflicts["first_publish_year"]] == [
        "openlibrary:OL9002W",
        "reference:The Closed Loop Brewhouse",
    ]
