"""Described art and book holdings: makers, title phrases, topic quotes and candidate works."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest

from pergamon.intents.holdings import (
    _ART_HEAD,
    HoldingsRoute,
    _appositive_title,
    _content_terms,
    _credits_maker,
    _eligible,
    _maker_first,
    _page_queries,
    _page_title,
    collect,
    explicit_title,
    interpret,
)
from pergamon.research import Record, RecordCall
from pergamon.run import Pick


def _route(question: str) -> HoldingsRoute:
    route = interpret(question)
    assert isinstance(route, HoldingsRoute), question
    return route


def _record(identifier: str, title: str, **facts: object) -> Record:
    return Record(id=identifier, kind="document", title=title, facts=facts)


class Run:
    """A scripted run: catalog reads and encyclopedia reads are answered by query text."""

    def __init__(
        self,
        catalog: dict[str, list[Pick]] | None = None,
        pages: dict[str, list[Pick]] | None = None,
        budget: int = 20,
    ) -> None:
        self.catalog = catalog or {}
        self.pages = pages or {}
        self.budget = budget
        self.queries: list[tuple[str, str]] = []
        self.notes: list[tuple[str, bool]] = []
        self.request = SimpleNamespace(question="")

    @property
    def remaining(self) -> int:
        return self.budget - len(self.queries)

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read_many(
        self, calls: list[RecordCall], size: int, **kwargs: object
    ) -> list[list[Pick]]:
        groups = []
        for item in calls:
            query = str(item.options["query"])
            self.queries.append((item.provider, query))
            groups.append(self.catalog.get(query, []))
        return groups

    async def read(self, item: RecordCall, size: int = 10, **kwargs: object) -> list[Pick]:
        query = str(item.options["query"])
        self.queries.append((item.provider, query))
        return self.pages.get(query, [])


# ---------------------------------------------------------------------------------------
# Titles and makers named by the wording
# ---------------------------------------------------------------------------------------


def test_a_title_marked_anywhere_in_the_question_is_the_title() -> None:
    route = _route(
        "Which Rosa Valdez painting in the Cleveland Museum of Art is titled The Lantern "
        "Seller, and what year does the museum give it?"
    )
    assert route.title == "The Lantern Seller"
    assert route.creator == "Rosa Valdez" and route.creator_strict
    assert route.museum == "clevelandart"
    assert route.calls[0].options["query"] == "Rosa Valdez The Lantern Seller"


def test_so_called_and_unanswered_calls_are_not_titles() -> None:
    assert explicit_title("What is the so-called Cleveland portrait called?") is None
    assert explicit_title("Which painting is called something the museum never named?") is None


def test_a_family_name_with_a_particle_is_one_maker() -> None:
    route = _route(
        "Which Jan van Hoorne canvas in the Art Institute of Chicago shows a miller asleep, "
        "and what is its object number?"
    )
    assert route.creator == "Jan van Hoorne" and route.creator_strict
    assert route.museum == "artic"
    # The museum's own name is not a word of the description.
    assert "institute" not in route.terms
    assert "institute" not in str(route.calls[0].options["query"])


def test_a_possessive_keeps_the_maker_across_describing_words() -> None:
    route = _route(
        "Wren Alder's grey-toned painting of a garden gate, Gate in Autumn Light, hangs in "
        "Chicago. What medium does the museum list?"
    )
    assert route.creator == "Wren Alder" and route.creator_strict and not route.creator_inferred
    assert route.object_kind == "Painting"


def test_a_comma_phrase_after_a_description_is_only_a_candidate_title() -> None:
    route = _route(
        "Wren Alder's grey-toned painting of a garden gate, Gate in Autumn Light, hangs in "
        "Chicago. What medium does the museum list?"
    )
    assert route.title is None
    assert route.candidate_title == "Gate in Autumn Light"
    assert route.calls[0].options["query"] == "Wren Alder Gate in Autumn Light"
    # The description stays available as the fallback search.
    assert (
        route.described_calls
        and route.described_calls[0].options["query"] != (route.calls[0].options["query"])
    )


@pytest.mark.parametrize(
    "text",
    (
        "A painting of a harbor at dusk, Marta Lindqvist, hangs in Chicago.",
        "A painting of a harbor, Chicago Illinois.",
        "A painting of a harbor, and what is its date?",
        "A painting of a harbor, Open Library.",
    ),
)
def test_a_name_or_place_after_a_comma_is_not_taken_for_a_title(text: str) -> None:
    assert _appositive_title(text, None) is None


def test_maker_before_a_work_noun_needs_a_full_name_and_no_verb_between() -> None:
    assert _maker_first("Which Mary Roe painting hangs here?", None, _ART_HEAD) == "Mary Roe"
    assert _maker_first("Odalys Vantongeren admired a painting of a mill.", None, _ART_HEAD) is None
    assert _maker_first("Which Cassatt painting is it?", None, _ART_HEAD) is None
    assert _maker_first("The Art Institute's Mary Roe print shows a mill.", None, _ART_HEAD) == (
        "Mary Roe"
    )


def test_a_quoted_topic_is_a_clue_not_a_title_and_does_not_defer() -> None:
    route = _route(
        'Which nonfiction book by Mara Linden about "the quiet year" among lighthouse families '
        "is in Open Library, and when was it first published?"
    )
    assert route.collection == "book" and route.title is None
    assert route.phrases == ("the quiet year",)
    assert route.creator == "Mara Linden" and route.creator_strict
    assert "library" not in route.terms and "nonfiction" not in route.terms
    assert "among" not in route.terms
    assert explicit_title('A book about "the quiet year" by Mara Linden.') is None


def test_a_quoted_title_still_belongs_to_the_collection_parser() -> None:
    assert interpret('Look up the novel "The Salt Road" in Open Library.') is None


def test_content_terms_skip_the_name_of_the_catalog_asked() -> None:
    terms = _content_terms(
        "A harbor scene held by the Art Institute of Chicago, listed in Open Library too",
        None,
        None,
        None,
    )
    assert "institute" not in terms and "library" not in terms and "harbor" in terms


# ---------------------------------------------------------------------------------------
# Catalog class filter
# ---------------------------------------------------------------------------------------


def test_the_named_class_of_object_excludes_other_classes_in_either_museum() -> None:
    route = _route(
        "Which Elena Voss oil painting in the Cleveland Museum of Art shows two sailors "
        "mending a net at a harbor cafe, and what is its accession number?"
    )
    assert route.object_kind == "Painting"
    print_ = Pick(0, _record("c:1", "Harbor Cafe", authors=["Elena Voss"], object_type="Print"))
    paint = Pick(0, _record("c:2", "Harbor Cafe", authors=["Elena Voss"], object_type="Painting"))
    unknown = Pick(0, _record("c:3", "Harbor Cafe", authors=["Elena Voss"]))
    assert not _eligible(print_, route.model_copy(update={"title": "Harbor Cafe"}), ())
    assert _eligible(paint, route.model_copy(update={"title": "Harbor Cafe"}), ())
    assert _eligible(unknown, route.model_copy(update={"title": "Harbor Cafe"}), ())


# ---------------------------------------------------------------------------------------
# Selection from the publisher
# ---------------------------------------------------------------------------------------


def test_a_candidate_title_is_kept_only_when_the_museum_record_carries_it() -> None:
    route = _route(
        "Wren Alder's grey-toned painting of a garden gate, Gate in Autumn Light, hangs in "
        "Chicago. What medium does the museum list?"
    )
    held = Pick(
        0,
        _record(
            "artic:1",
            "Gate in Autumn Light",
            authors=["Wren Alder (American, 1880-1950)"],
            medium="Oil on canvas",
            artwork_type="Painting",
        ),
    )
    other = Pick(
        0,
        _record(
            "artic:2",
            "Gate in Autumn Light",
            authors=["Someone Else (French, 1850-1900)"],
            artwork_type="Painting",
        ),
    )
    run = Run(catalog={"Wren Alder Gate in Autumn Light": [other, held]})
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "artic:1"
    assert not row.gaps and all(cell.confidence == "direct" for cell in row.fields.values())


def test_a_candidate_title_the_museum_lacks_falls_back_to_the_description() -> None:
    route = _route(
        "Wren Alder's grey-toned painting of a garden gate, Gate in Autumn Light, hangs in "
        "Chicago. What medium does the museum list?"
    )
    unrelated = Pick(
        0,
        _record(
            "artic:9",
            "Harbor Morning",
            authors=["Wren Alder (American, 1880-1950)"],
            artwork_type="Painting",
        ),
    )
    run = Run(catalog={"Wren Alder Gate in Autumn Light": [unrelated]}, pages={})
    assert asyncio.run(collect(run, route)) == []  # type: ignore[arg-type]
    queried = [query for provider, query in run.queries if provider == "artic"]
    assert queried[0] == "Wren Alder Gate in Autumn Light"
    assert route.described_calls[0].options["query"] in queried
    assert any(incomplete for _, incomplete in run.notes)


def test_an_inferred_maker_the_museum_does_not_credit_becomes_a_clue() -> None:
    route = _route(
        "Which Roman Mosaic print in the Cleveland Museum of Art is titled Floor of the Baths, "
        "and what accession number does it have?"
    )
    assert route.creator_inferred and route.creator == "Roman Mosaic"
    floor = Pick(
        0,
        _record(
            "clevelandart:1.2",
            "Floor of the Baths",
            authors=["Unknown Roman workshop"],
            object_type="Print",
        ),
    )
    run = Run(catalog={route.calls[0].options["query"]: [floor]})  # type: ignore[dict-item]
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "clevelandart:1.2"
    assert any("treated as a" in note for note, _ in run.notes)


def _page(identifier: str, title: str, summary: str, extract: str | None = None) -> Pick:
    facts: dict[str, object] = {"summary": summary}
    if extract:
        facts["extract"] = extract
    return Pick(1, _record(identifier, title, **facts))


_VOSS = (
    "Which Elena Voss oil painting in the Cleveland Museum of Art shows two sailors mending "
    "a net at a harbor cafe, and what is its accession number?"
)


def test_the_collection_settles_between_reference_works_that_fit_equally() -> None:
    route = _route(_VOSS)
    mending = _page(
        "w:1",
        "Net Menders",
        "Net Menders is a 1911 oil painting by the American artist Elena Voss showing two "
        "sailors mending a net.",
    )
    cafe = _page(
        "w:2",
        "Harbor Cafe",
        "Harbor Cafe is a 1913 oil painting by the American artist Elena Voss showing two "
        "sailors at a harbor cafe.",
    )
    held = Pick(
        0,
        _record(
            "clevelandart:1911.4",
            "Net Menders",
            authors=["Elena Voss (American, 1870-1940)"],
            object_type="Painting",
            technique="oil on canvas",
        ),
    )
    run = Run(
        catalog={"Elena Voss Net Menders": [held], "Elena Voss Harbor Cafe": []},
        pages={"voss sailors mending": [mending, cafe]},
    )
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "clevelandart:1911.4"
    assert all(cell.confidence == "direct" for cell in row.fields.values())
    assert not row.gaps
    # The work the museum does not hold was looked up and set aside, not cited.
    assert ("clevelandart", "Elena Voss Harbor Cafe") in run.queries


def test_equally_fitting_works_in_the_collection_are_candidates_not_an_answer() -> None:
    route = _route(_VOSS)
    # Neither title shares a word with the description, and both leads read the same.
    summary = "{} is a {} oil painting by Elena Voss of two sailors mending a net."
    pages = [
        _page("w:1", "Vesper Hour", summary.format("Vesper Hour", 1911)),
        _page("w:2", "Matin Light", summary.format("Matin Light", 1913)),
    ]
    held = {"Vesper Hour": "clevelandart:1911.4", "Matin Light": "clevelandart:1913.7"}
    catalog = {
        f"Elena Voss {title}": [
            Pick(
                0,
                _record(
                    identifier,
                    title,
                    authors=["Elena Voss (American, 1870-1940)"],
                    object_type="Painting",
                ),
            )
        ]
        for title, identifier in held.items()
    }
    run = Run(catalog=catalog, pages={"voss sailors mending": pages})
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert {row.key for row in rows} == set(held.values())
    for row in rows:
        assert row.gaps and all(cell.confidence == "candidate" for cell in row.fields.values())
    assert any("equally well" in note and incomplete for note, incomplete in run.notes)


def test_a_work_that_meets_too_few_clues_is_a_candidate_not_an_answer() -> None:
    route = _route(
        "Which Toma Ricci novel about a ferryman carrying a lost bell across a frozen river to a "
        "drowned chapel does Open Library list?"
    )
    page = _page(
        "w:1",
        "The Long Crossing",
        "The Long Crossing is a 1999 novel by Toma Ricci about a ferryman.",
    )
    edition = Pick(
        0,
        _record(
            "openlibrary:OL1W",
            "The Long Crossing",
            authors=["Toma Ricci"],
            first_publish_year=1999,
            edition_count=3,
        ),
    )
    run = Run(
        catalog={"title:(long crossing)": [edition]},
        pages={"ricci ferryman drowned": [page]},
    )
    rows = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert [row.key for row in rows] == ["openlibrary:OL1W"]
    assert rows[0].gaps and all(c.confidence == "candidate" for c in rows[0].fields.values())
    assert any("clues" in note and incomplete for note, incomplete in run.notes)


def test_a_maker_credited_only_in_the_setting_does_not_make_the_work_theirs() -> None:
    names = ["maren", "holloway"]
    co_written = (
        "Tides of the Reach is a 2008 novel by Tobias Holloway and Ines Park, set in the "
        "world created by Maren Holloway."
    )
    assert not _credits_maker(co_written, names)
    assert _credits_maker("Tides of the Reach is a 1965 novel by author Maren Holloway.", names)
    assert _credits_maker("The Reach is a 1970 novel by Ines Park and Maren Holloway.", names)
    assert not _credits_maker("The Reach is a 1970 novel by Tobias Holloway.", names)


def test_narrower_searches_drop_words_and_stay_within_the_search_budget() -> None:
    route = _route(_VOSS)
    basic, narrower = _page_queries(route, "voss")
    assert basic[0] == "voss sailors mending"
    assert len(basic) + len(narrower) <= 5
    assert len(set(basic + narrower)) == len(basic) + len(narrower)
    assert all(len(query.split()) <= 4 for query in basic + narrower)


def test_a_search_with_no_pages_does_not_widen_into_more_searches() -> None:
    route = _route(_VOSS)
    run = Run(catalog={}, pages={})
    asyncio.run(collect(run, route))  # type: ignore[arg-type]
    wikipedia = [query for provider, query in run.queries if provider == "wikipedia"]
    assert len(wikipedia) == 2


# ---------------------------------------------------------------------------------------
# A description names the work that introduces its subject, not a later installment
# ---------------------------------------------------------------------------------------

_SALVAGER = (
    "Maren Holloway's tidal-world fantasy novel about Ilse Corran, a salvager of drowned "
    "ships: which work does Open Library list?"
)
_FIRST = (
    "Salt Harbor is a 1965 fantasy novel by Maren Holloway, set in a tidal world where "
    "Ilse Corran works as a salvager of drowned ships."
)
_LATER = (
    "Salt Harbor Wakes is a 1976 fantasy novel by Maren Holloway, the third in her Salt "
    "series. Ilse Corran, a salvager, returns to the tidal world and its drowned ships."
)


def _edition(identifier: str, title: str, year: int, editions: int) -> Pick:
    return Pick(
        0,
        _record(
            identifier,
            title,
            authors=["Maren Holloway"],
            first_publish_year=year,
            edition_count=editions,
        ),
    )


def _holloway_catalog() -> dict[str, list[Pick]]:
    return {
        "title:(salt harbor)": [_edition("openlibrary:OL1W", "Salt Harbor", 1965, 40)],
        "title:(salt harbor wakes)": [_edition("openlibrary:OL2W", "Salt Harbor Wakes", 1976, 9)],
    }


def test_a_later_installment_is_penalized_and_the_search_looks_further() -> None:
    route = _route(_SALVAGER)
    assert not route.series_wording
    basic, narrower = _page_queries(route, "holloway")
    # Only the sequel's article reaches the first searches; the original turns up when the
    # search drops words.
    pages = {basic[0]: [_page("w:2", "Salt Harbor Wakes", _LATER)]}
    pages[narrower[0]] = [_page("w:1", "Salt Harbor", _FIRST)]
    run = Run(catalog=_holloway_catalog(), pages=pages)
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "openlibrary:OL1W"
    assert not row.gaps and all(cell.confidence == "direct" for cell in row.fields.values())


def test_a_lone_later_installment_is_offered_as_a_candidate() -> None:
    route = _route(_SALVAGER)
    basic, narrower = _page_queries(route, "holloway")
    pages = {query: [_page("w:2", "Salt Harbor Wakes", _LATER)] for query in [*basic, *narrower]}
    run = Run(catalog=_holloway_catalog(), pages=pages)
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "openlibrary:OL2W"
    assert "later installment" in row.gaps["ambiguous"]
    assert all(cell.confidence == "candidate" for cell in row.fields.values())
    assert any("installment" in note and incomplete for note, incomplete in run.notes)


def test_a_question_that_asks_for_the_sequel_accepts_it() -> None:
    route = _route(_SALVAGER.replace("fantasy novel", "fantasy sequel novel"))
    assert route.series_wording
    basic, _ = _page_queries(route, "holloway")
    run = Run(
        catalog=_holloway_catalog(),
        pages={basic[0]: [_page("w:2", "Salt Harbor Wakes", _LATER)]},
    )
    (row,) = asyncio.run(collect(run, route))  # type: ignore[arg-type]
    assert row.key == "openlibrary:OL2W" and not row.gaps


def test_a_creators_bibliography_is_not_one_of_their_works() -> None:
    assert _page_title("Maren Holloway bibliography") is None
    assert _page_title("Bibliography of Maren Holloway") is None
    assert _page_title("Salt Harbor (novel)") == "Salt Harbor"
