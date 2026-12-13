"""A "by" inside a quoted title is not a byline, and a multi-name byline keeps the work title."""

import pytest

from pergamon.papers import PaperRoute, interpret


def _route(text: str) -> PaperRoute:
    route = interpret(text)
    assert isinstance(route, PaperRoute)
    return route


@pytest.mark.parametrize(
    "title",
    [
        "Learning by Doing: Experience in Production",
        "Gradient Estimation by Sampling Latent Trajectories",
    ],
)
def test_by_inside_a_quoted_title_credits_no_author(title: str):
    route = _route(f'Who wrote "{title}" and in which journal was it published?')
    assert route.authors == []
    assert route.subject == title
    assert str(route.calls[0].options["query"]) == title


def test_by_inside_a_quoted_arxiv_title_does_not_become_an_author_constraint():
    title = "Image Segmentation by Iterative Region Merging"
    route = _route(f'What is the arXiv number of the paper "{title}", and who is its first author?')
    query = str(route.calls[0].options["query"])
    assert "au:" not in query
    assert f'ti:"{title}"' in query


def test_comma_list_byline_with_a_year_keeps_every_author_and_the_quoted_title():
    route = _route(
        'What is the DOI of the 1999 paper by Smith, Jones and Lee titled "Trade by Design"?'
    )
    assert route.authors == ["Smith", "Jones", "Lee"]
    assert route.subject == "Trade by Design"
    assert route.year == 1999
    assert str(route.calls[0].options["query"]).startswith("Trade by Design")


def test_ampersand_byline_names_both_authors():
    route = _route(
        'Which 2001 article by Alice Smith & Bob Jones "Growth in Cities" has which DOI?'
    )
    assert route.authors == ["Smith", "Jones"]
    assert route.subject == "Growth in Cities"


def test_title_after_doi_of_is_kept_with_a_byline_and_year():
    title = "Grammar Induction by Minimum Description Length"
    route = _route(f'DOI of "{title}" (2003) by Wei He and Ana Ruiz?')
    assert route.subject == title
    assert route.authors == ["He", "Ruiz"]
    assert "Length" not in route.authors


def test_a_comma_without_a_closing_joiner_is_not_a_name_list():
    route = _route("Which journal published the 2003 paper by Smith, Nature 2003 on glaciers?")
    assert route.authors == ["Smith"]
