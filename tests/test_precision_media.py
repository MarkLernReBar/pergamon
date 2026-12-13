"""A catalog named in the question reads the subject the question names.

Subjects here are not the receipts': the rules under test are that a catalog's
own name is enough to route a plain title lookup, that connector and frame words
do not become part of a title, and that "of" inside an act's name is not read as
the frame word before a shorter act.
"""

from __future__ import annotations

import pytest

from pergamon.intents.entertainment import EntertainmentRoute, interpret


def _query(question: str) -> tuple[str, str] | None:
    route = interpret(question)
    if not isinstance(route, EntertainmentRoute) or not route.calls:
        return None
    return route.calls[0].provider, str(route.calls[0].options["query"])


@pytest.mark.parametrize(
    ("question", "title"),
    [
        ("Which genre does TVmaze file Cheers under, and what is its show ID?", "Cheers"),
        (
            "What is the TVmaze ID of the original Battlestar Galactica rather than the remake?",
            "Battlestar Galactica",
        ),
        (
            "What genres does TVmaze list for the TV series Lost in Space, and its ID?",
            "Lost in Space",
        ),
        ("What is the show ID for The Expanse on TVmaze?", "The Expanse"),
        ("Tell me the TVmaze ID of Fringe.", "Fringe"),
        ("What is the TVmaze page for Doctor Who (2005)?", "Doctor Who"),
        ('Find the TVmaze record for "Mr. Robot".', "Mr. Robot"),
    ],
)
def test_a_named_title_is_looked_up_in_the_named_catalog(question: str, title: str) -> None:
    assert _query(question) == ("tvmaze", title)


@pytest.mark.parametrize(
    "question",
    [
        # Two titles cannot both be the subject of one lookup.
        "Does TVmaze file Frasier or Cheers as the longer run?",
        # A place in a plot description is not a title.
        "Which TV drama follows a ferry captain in a Norwegian fjord, and its TVMaze genres?",
        # Not a title lookup at all.
        "Which network does TVmaze list for Fringe?",
        "How many episodes does TVmaze count for Fringe?",
    ],
)
def test_no_title_is_invented_when_the_question_names_none_or_several(question: str) -> None:
    assert _query(question) is None


@pytest.mark.parametrize(
    ("question", "artist"),
    [
        (
            "What is the MusicBrainz artist ID of the American funk band Tower of Power?",
            "Tower of Power",
        ),
        (
            "Which MusicBrainz entry belongs to the rock band Queens of the Stone Age?",
            "Queens of the Stone Age",
        ),
        ("What is the MusicBrainz artist ID of Kraftwerk?", "Kraftwerk"),
    ],
)
def test_of_inside_an_act_name_keeps_the_whole_name(question: str, artist: str) -> None:
    assert _query(question) == ("musicbrainz", artist)
