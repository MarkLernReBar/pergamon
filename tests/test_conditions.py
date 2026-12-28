"""A plan names every limit of the question that it does not apply."""

from __future__ import annotations

import pytest
from test_agent_sessions import local
from test_prospect import TASK, directory

from pergamon.conditions import not_applied, split_name, split_place

COUNT = "with at least 20 trucks"


@pytest.mark.parametrize(
    "task",
    [
        f"Enrich Acme Roofing in Dayton, OH {COUNT}",
        f"Enrich Acme Roofing {COUNT} in Dayton, OH",
        f"Find contacts at Acme Roofing in Dayton, OH {COUNT}",
        f"Who is the owner of Acme Roofing in Dayton, OH {COUNT}",
        f"Find the work email of Jane Doe at Acme Roofing in Dayton, OH {COUNT}",
    ],
)
def test_one_company_is_read_and_the_condition_is_named(settings, task: str) -> None:
    with local(settings) as client:
        plan = client.plan(task)
        assert plan.question_status == "ready" and plan.workflow and plan.workflow.research
        inputs = plan.workflow.research.inputs
        assert (inputs["query"], inputs["location"]) == ("Acme Roofing", "Dayton, OH")
        [problem] = plan.workflow.problems
        assert problem == f"the condition '{COUNT}', which the business directories cannot check"
        assert problem in plan.guidance
        assert plan.objective is None or plan.objective.location == "Dayton, OH"
        assert COUNT in client.agent({"query": task}).guidance


def test_a_missing_place_does_not_hide_the_condition(settings) -> None:
    with local(settings) as client:
        plan = client.plan(f"Enrich Acme Roofing {COUNT}")
    assert plan.question_status == "clarify" and plan.workflow.required == ["location"]
    assert COUNT in plan.guidance and "Resolve location and plan again" in plan.guidance


def test_the_answer_of_a_run_keeps_what_was_left_out(settings) -> None:
    with local(settings, directory) as client:
        found = client.agent({"query": f"{TASK} {COUNT}", "preview": False})
        assert found.result and found.result.rows and COUNT in found.guidance
        plain = client.agent({"query": TASK, "preview": False})
        assert "Left out" not in plain.guidance and not plain.guidance.startswith("This plan")


LEI = "5493001KJTIIGC8Y1R12"
WINDOW = "for FY2026 between 2026-01-01 and 2026-02-01"
ASKED, DAYS = "Which schools in Ohio requested internet", "from 2026-01-01 to 2026-01-20"
FOOD = "Find new food licenses in Chicago, IL"
BOARD = "https://boards.greenhouse.io/acme"


@pytest.mark.parametrize(
    ("task", "left_out"),
    [
        (f"Who owns LEI {LEI} with more than 20 trucks", ["with more than 20 trucks"]),
        (
            f"Which libraries in Dayton, Ohio requested internet {WINDOW} with over 500 users",
            ["in Dayton, Ohio", "with over 500 users"],
        ),
        (f"Which schools in Ohio requested internet {WINDOW}", []),
        (
            f'Show job descriptions with "Python" at {BOARD} in Austin, TX without a degree',
            ["in Austin, TX", "without a degree"],
        ),
        (
            "Find new food licenses in Chicago, IL from January 3 to January 20, 2026 with a deck",
            ["with a deck"],
        ),
        ("Find new restaurant licenses in Chicago, IL from January 3 to January 20, 2026", []),
        (f"{FOOD} from 2026-01-03 to 2026-01-20 inclusive", []),
        (f"{FOOD} between 2026-01-03 and 2026-01-20 (last month)", ["last month"]),
        (f"{ASKED} in FY2026 {DAYS}", []),
        (f"{ASKED} in Funding Year 2026 {DAYS}", []),
        (f"{ASKED} for FY2026 in January {DAYS}", []),
        (f"{ASKED} for FY2026 in March {DAYS}", ["in March"]),
        (f"{ASKED} for FY2026 {DAYS} with over 20 users", ["with over 20 users"]),
    ],
)
def test_every_workflow_names_what_it_does_not_apply(
    settings, task: str, left_out: list[str]
) -> None:
    with local(settings) as client:
        plan = client.plan(task)
    assert plan.question_status == "ready"
    assert [one.split("'")[1] for one in plan.workflow.problems] == left_out
    assert all(one in plan.guidance for one in left_out)


def test_a_plain_question_about_one_company_names_its_condition(settings) -> None:
    with local(settings) as client:
        plan = client.plan("Does Acme Roofing in Dayton, OH have at least 20 trucks")
        assert plan.candidates[0].capability == "carriers.search"
        assert "Not applied: 'have at least 20 trucks'" in plan.guidance
        assert "have at least 20 trucks" in plan.candidates[0].problems[-1]
        inputs = {"name": "Acme Roofing", "state": "OH"}
        task = "Does Acme Roofing have at least 20 trucks"
        assert "Not applied" in client.plan(task, inputs=inputs).guidance
        inputs["min_trucks"] = 20
        plan = client.plan(task, inputs=inputs)
        assert plan.calls and "Not applied" not in plan.guidance
        assert not plan.candidates[0].problems


def test_a_call_without_options_says_that_it_holds_nothing_of_the_question(settings) -> None:
    with local(settings) as client:
        plan = client.plan("Find open UK roofing contracts over 1 million")
    assert plan.calls and not plan.calls[0].options
    assert "These calls set no option from the question" in plan.guidance
    assert "Not applied: 'over 1 million'" in plan.guidance


def test_a_question_in_plain_words_names_only_the_limit_that_no_call_holds(settings) -> None:
    quakes = "Which earthquakes above magnitude 5 struck in the past week"
    with local(settings) as client:
        whole = client.plan(quakes, as_question=True)
        assert whole.calls[0].options["min_magnitude"] == 5
        assert "Not applied" not in whole.guidance and not whole.left_out()
        task = f"{quakes} with at least 100 injured"
        part = client.plan(task, as_question=True)
        assert part.question_status == "ready" and part.calls[0].options["min_magnitude"] == 5
        assert "Not applied: 'with at least 100 injured'" in part.guidance
        assert "'with at least 100 injured'" in client.agent({"query": task}).guidance


@pytest.mark.parametrize(
    ("task", "limit"),
    [
        (
            "Which charity is registered under number 1089464 in England and Wales with more than "
            "200 staff",
            "with more than 200 staff",
        ),
        (
            "Which Mary Cassatt painting in the Art Institute of Chicago is titled The Child's "
            "Bath, and what year does the museum assign to it without a website",
            "without a website",
        ),
    ],
)
def test_the_question_itself_is_no_applied_limit(settings, task: str, limit: str) -> None:
    """Some routes keep the question, or words of it, to compare them with the records."""
    with local(settings) as client:
        plan = client.plan(task, as_question=True)
        assert plan.question_status == "ready" and plan.calls
        assert f"Not applied: '{limit}'" in plan.guidance
        assert limit in client.agent({"query": task}).guidance


@pytest.mark.parametrize(
    ("condition", "place"),
    [
        ("without a website", "Dayton, OH"),
        ("since 2019", "Dayton, OH"),
        ("since January 2026", "Dayton, OH"),
        ("that are hiring", "Dayton, OH"),
        ("with between 20 and 50 trucks", "Dayton, OH"),
        ("with over $5M in revenue", "Dayton, OH"),
    ],
)
def test_a_condition_between_a_company_and_its_place_is_no_name(
    settings, condition: str, place: str
) -> None:
    with local(settings) as client:
        plan = client.plan(f"Enrich Acme Roofing {condition} in {place}")
        owner = client.plan(f"Who is the owner of Acme Roofing {condition} in {place}")
    for one in (plan, owner):
        inputs = one.workflow.research.inputs
        assert (inputs["query"], inputs["location"]) == ("Acme Roofing", place)
        assert f"'{condition}'" in one.guidance
    assert owner.objective.company == "Acme Roofing"


@pytest.mark.parametrize(
    ("question", "inputs", "left_out"),
    [
        # A day, a month or a limit on the other side is no count.
        ("firms with at least 20 trucks", {"filed_to": "2026-01-20"}, ["with at least 20 trucks"]),
        ("firms with at least 20 trucks", {"max_trucks": 20}, ["with at least 20 trucks"]),
        ("firms with under 20 trucks", {"min_trucks": 20}, ["with under 20 trucks"]),
        ("firms with under 20 trucks", {"max_trucks": 20}, []),
        ("firms with revenue over $5M", {"min_revenue": 5_000_000}, []),
        ("firms with revenue over $5M", {"min_rating": 5}, ["over $5M"]),
        ("firms with more than one million in revenue", {"min_revenue": 1_000_000}, []),
        ("firms with more than one million in revenue", {}, ["with more than one million"]),
        ("firms with 20 to 50 trucks", {"min_trucks": 20, "max_trucks": 50}, []),
        ("firms with 20 to 50 trucks", {"min_trucks": 20}, ["with 20 to 50 trucks"]),
        ("firms that have between 20 and 50 trucks", {}, ["have between 20 and 50 trucks"]),
        ("Which firms in Ohio run 20 trucks", {}, ["run 20 trucks"]),
        ("Which firms operate 20-30 trucks", {}, ["operate 20-30 trucks"]),
        ("roofers opened since January 2026", {"issued_from": "2026-01-01"}, []),
        (
            "roofers opened since January 2026",
            {"issued_from": "2026-02-01"},
            ["since January 2026"],
        ),
        ("roofers opened after March 3rd, 2026", {"issued_from": "2026-03-03"}, []),
        ("roofers within 20 miles of Dayton", {}, ["within 20 miles"]),
        ("firms with over 20 trucks since 2019", {}, ["with over 20 trucks", "since 2019"]),
        ("At least 20 trucks in Ohio", {}, ["at least 20 trucks"]),
        ("WHICH FIRMS HAVE OVER 20 TRUCKS SINCE 2019", {"since": 2019}, ["HAVE OVER 20 TRUCKS"]),
        # A name, a title and a street are no limit.
        ("Does Over 40 Truck Repair have a license in Ohio", {}, []),
        ("Over 40 Truck Repair in Ohio", {}, []),
        ("Does Doctors Without Borders have open jobs", {}, []),
        ("Who owns Boys Over 5 LLC", {}, []),
        ("Show bids for the bridge over 5th street in Dayton", {}, []),
        ('Which package is described as "Tables without tears"', {}, []),
        ("firms with over 1 million in revenue", {"min_revenue": 1_000_000}, []),
        ("firms with over 1 million in revenue", {"limit": 1}, ["with over 1 million"]),
        ("firms with at least 20 trucks", {"limit": 20}, ["with at least 20 trucks"]),
        ("firms with twenty trucks or more", {"min_trucks": 20}, []),
        ("firms with 2,500 employees", {"min_people": 2500}, []),
        ("firms founded since 2010", {"since": "2010-01-01"}, []),
        ("firms founded since 2010", {}, ["since 2010"]),
        ("plumbers without a website", {}, ["without a website"]),
        # An identifier, a name and a version are no limit.
        ("Which EIN is recorded under 94-2701513?", {}, []),
        ("the paper with the title Example", {}, []),
        ("Which Python does quillset 1.4.2 need", {}, []),
    ],
)
def test_a_limit_is_held_when_an_input_has_its_figure(
    question: str, inputs: dict[str, object], left_out: list[str]
) -> None:
    assert not_applied(question, inputs) == left_out


@pytest.mark.parametrize(
    "name",
    [
        "Doctors Without Borders",
        "Two Men and a Truck",
        "Pizza Under 500 Degrees",
        "Five Star Homes",
        "Pizza and 10 Pin Bowling",
        "Shop That Cares",
        "Doctors without Borders",
        "Bakery since 1950 LLC",
        "Coffee with a Cause",
        "Coffee with a cause",
        "Doctors without borders",
        "Toys without tears",
        "Two guys with a truck",
        "Room with 2 Views",
        "Man with 2 Vans",
        "Cafe with two owls",
        "Kids who are heroes",
        '"Bakery since 1950"',
        "Bridge over 5th Bakery",
        "9 to 5 Staffing",
        "3M",
    ],
)
def test_a_company_name_stays_whole(name: str) -> None:
    assert split_name(name) == (name, "")
    assert split_name(f"{name} {COUNT}") == (name, COUNT)


@pytest.mark.parametrize(
    "tail", ["in a 20-mile radius", "in an 8 mile radius", "if it has 20 vans"]
)
def test_the_whole_condition_leaves_the_place(tail: str) -> None:
    assert split_place(f"Dayton, OH {tail}") == ("Dayton, OH", tail)


@pytest.mark.parametrize("tail", ["without a website", "in business since 2010", "that is hiring"])
def test_a_clear_condition_without_a_count_leaves_the_name(tail: str) -> None:
    assert split_name(f"Acme Roofing {tail}") == ("Acme Roofing", tail)


@pytest.mark.parametrize(
    "place",
    ["Business Loop 70, Columbia, MO", "Sales Barn Rd, Dayton, OH", "business park, dayton, oh"],
)
def test_a_street_that_opens_like_a_figure_is_a_place(settings, place: str) -> None:
    with local(settings) as client:
        plan = client.plan(f"Enrich Acme Roofing in {place}")
    assert plan.question_status == "ready" and plan.workflow and plan.workflow.research
    assert plan.workflow.research.inputs["location"] == place and not plan.workflow.problems


@pytest.mark.parametrize(
    "tail", ["with 20 trucks", "with 20 delivery trucks", "with $5M in sales", "with 2k employees"]
)
def test_a_count_of_a_looked_for_thing_leaves_the_name(tail: str) -> None:
    assert split_name(f"Acme Roofing {tail}") == ("Acme Roofing", tail)
