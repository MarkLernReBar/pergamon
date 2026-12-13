"""Questions whose meaning depends on the relationship between clauses."""

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intent import interpret
from pergamon.intents import locations


@pytest.fixture
def private(settings):
    contacts = []

    def observe(request):
        contacts.append(request.url.host)
        return httpx.Response(400)

    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(observe), resolve_dns=False)
    ) as client:
        yield client, contacts


@pytest.mark.parametrize(
    "question",
    [
        "Could you verify whether a named applicant received their diploma at this university?",
        "Did Lakeside College confer a degree on our candidate?",
        "Did the registered letter reach the recipient yesterday?",
        "List the people made redundant at a named company last month.",
        "Reorganize all files in this folder by modification date.",
        "Find a current technician's name from private bank records.",
        "What do you think interest rates will do next year?",
        "How much is the firm valued at during the latest financing round?",
        "Give the distributor a call to discuss pricing.",
        "Please ring the manufacturer for a discount.",
        "Could you phone the client and check the invoice?",
        "Where are mortgage rates headed next month?",
        "Please put my cafe on the local business register.",
        "Could you register my store with the county?",
    ],
)
def test_unsupported_personal_checks_never_reach_publishers(private, question):
    api, contacts = private
    answer = api.post("/v1/ask", json={"question": question}).json()
    assert answer["status"] == "unsupported"
    assert answer["guidance"] and not answer["calls"] and not answer["sources"]
    assert not contacts


@pytest.mark.parametrize(
    "question",
    [
        "The project is worth 52,000. Convert that into euros.",
        "How many employees does Mill Town Works say it has?",
        "Add up all procurement notices awarded to Company Z.",
        "Pull an issuer's filings from last year.",
        "What's the annual yield on Maple Bank's savings accounts?",
        "How much interest can I get on deposits with North Bank?",
        "Is Birch Community Care registered as a charity?",
        "Is Lake Foods recognised as a non-profit?",
        "What is the total number of complaints about Oak Transit for 2023?",
    ],
)
def test_no_currency_or_registry_identifier(private, question):
    api, contacts = private
    answer = api.post("/v1/ask", json={"question": question}).json()
    assert answer["status"] == "clarify" and answer["guidance"]
    assert not answer["calls"] and not contacts


def test_explicit_archive_item_stays_an_exact_lookup(private):
    api, contacts = private
    question = (
        "Archive item SummerTour1984 is a travel film about a road trip. "
        "Give me the title, date and production company."
    )
    result = api.post("/v1/ask", json={"question": question, "preview": True}).json()
    assert not contacts
    assert result["status"] == "preview"
    assert len(result["calls"]) == 1
    call = result["calls"][0]
    assert (call["provider"], call["capability"]) == ("internetarchive", "items.get")
    assert call["options"] == {"identifier": "SummerTour1984"}


def test_requested_identifier_is_not_a_supplied_identifier(private):
    api, contacts = private
    question = (
        "Clara Blake's 1913 silent film about a railway journey is in a public archive. "
        "Find it and give the archive item identifier and the catalog title."
    )
    result = api.post("/v1/ask", json={"question": question, "preview": True}).json()
    assert not contacts
    assert result["calls"][0]["capability"] == "items.search"
    assert "Clara Blake" in result["calls"][0]["options"]["query"]


def test_zip_weather_input_chooses_real_first_hop(private):
    api, contacts = private
    inputs = {"country": "us", "postal_code": "02139"}
    task = "current air temperature at US ZIP 02139"
    query = {"task": task, "inputs": inputs}
    plan = api.post("/v1/plan", json=query).json()
    (call,) = plan["calls"]
    assert call["provider"] == "zippopotam" and call["capability"] == "postal.lookup"
    assert call["options"] == inputs and "related" in plan["guidance"]
    for text in ("aviationweather:metar.current", "openmeteo:forecast.get", "Find flights"):
        assert not api.post("/v1/plan", json=dict(query, task=text)).json()["calls"]
    assert not contacts


def test_subject_boundaries_for_vehicle_rail_and_city():
    model = locations.interpret("Toyota recalled some 2021 Corollas because of a defect.")
    assert model.calls[0].options["model"] == "Corolla"
    suv = locations.interpret("Look up recalls for a 2022 Volkswagen Atlas.")
    assert suv.calls[0].options["model"] == "Atlas"
    station = locations.interpret("What UIC code does Zürich HB have, and at what latitude?")
    assert station.calls[0].options["query"] == "Zürich HB"
    town = interpret("Which province does the city of Treviso belong to, and what is its latitude?")
    assert town.calls[0].capability == "geocoding.search"
    assert town.calls[0].options["name"] == "Treviso"
