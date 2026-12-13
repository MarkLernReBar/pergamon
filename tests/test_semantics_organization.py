from __future__ import annotations

import pytest

from pergamon.intents.organizations import _carries, _flat, interpret
from pergamon.research import Record
from pergamon.run import Pick


def _call(question: str):
    route = interpret(question)
    assert route is not None and len(route.calls) == 1, question
    return route.calls[0]


@pytest.mark.parametrize(
    "question",
    [
        "What is the LEI of Philips N.V. (not Koninklijke Philips Holding N.V.)?",
        "What is the LEI of Philips N.V., not Koninklijke Philips Holding N.V.?",
        "What is the LEI of Philips N.V., rather than Philips Holding N.V.?",
        'What is the LEI of Philips N.V. (excluding "Philips Holding N.V.")?',
    ],
)
def test_an_explicitly_excluded_company_is_not_the_subject(question: str) -> None:
    call = _call(question)
    assert call.provider == "gleif"
    assert call.options["query"] == "Philips N.V."


def test_a_negation_that_is_not_a_name_changes_nothing() -> None:
    call = _call("What is the LEI of Kone Oyj, and is it not registered in Finland?")
    assert call.options["query"] == "Kone Oyj"


@pytest.mark.parametrize(
    ("question", "name"),
    [
        ("What is Equinor ASA's Norwegian organisation number?", "Equinor ASA"),
        ("Which French SIREN does Danone SA's registered office use?", "Danone SA"),
        ("What is the Mozilla Foundation's US EIN?", "Mozilla Foundation"),
    ],
)
def test_a_possessive_after_a_legal_form_ends_the_name(question: str, name: str) -> None:
    call = _call(question)
    assert name in call.options.values()


def test_a_norwegian_bank_is_searched_in_the_named_company_register() -> None:
    call = _call(
        "In the Norwegian Central Coordinating Register for Legal Entities, what legal "
        "form does Sparebanken Vest have and when was it registered?"
    )
    assert (call.provider, call.options["name"]) == ("brreg-enhetsregisteret", "Sparebanken Vest")


def test_a_filing_address_is_a_record_field_not_a_filings_request() -> None:
    call = _call("What is the EIN of the Wikimedia Foundation and what is its filing address city?")
    assert call.provider == "propublica-nonprofits"
    assert call.options == {"query": "Wikimedia Foundation"}


def _pick(title: str) -> Pick:
    return Pick(0, Record(id="propublica-nonprofits:1", kind="organization", title=title, facts={}))


def test_a_place_in_the_registered_name_still_carries_the_searched_name() -> None:
    target = _flat("Rockefeller Foundation")
    assert _carries(_pick("Rockefeller Foundation Of New York"), target)
    assert not _carries(_pick("Rockefeller Foundation Of The Moon"), target)
    assert not _carries(_pick("Rockefeller Foundation Kids"), target)
