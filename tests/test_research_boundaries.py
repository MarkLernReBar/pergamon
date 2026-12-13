import pytest

from pergamon.intent import interpret


@pytest.mark.parametrize("question,decision", [
    ("Convert the 900 contract amount to euros.", "clarify"),
    ("What were Pine Grove Cement's emissions in 2022?", "clarify"),
    ("What does a specific marketing director earn at their employer?", "unsupported"),
    ("What do suppliers think of this buyer's creditworthiness?", "unsupported"),
    ("How long is the queue right now at the branch?", "unsupported"),
])
def test_no_source_before_the_request_is_actionable(question, decision):
    route = interpret(question)
    assert route and getattr(route, decision) and not route.calls


def test_recall_and_city_subjects():
    recall = interpret("Did 2018 Toyota Camrys get recalled for a fuel pump problem?")
    assert recall and recall.calls[0].options["model"] == "Camry"
    city = interpret("Hiroshima: what coordinates does the map record for the city show?")
    assert city and city.settlement and city.target == "Hiroshima"
