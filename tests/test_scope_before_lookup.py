"""Protect public record queries from unbound subjects and unsupported time ranges."""

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.intent import boundary


@pytest.mark.parametrize(
    ("question", "status"),
    [
        ("Does our vendor have public awards?", "clarify"),
        ("Show remote openings matched to my experience.", "clarify"),
        ("Forecast temperatures in Florence over the next six months.", "unsupported"),
        ("What will the weather be like in Lima next year?", "unsupported"),
        ("Get current road traffic on the motorway to Bath.", "unsupported"),
        ("How much will copper cost next quarter?", "unsupported"),
        ("Please play my running playlist.", "unsupported"),
        ("Show me jobs on the Greenhouse board my recruiter mentioned.", "clarify"),
        ("Which investment will generate the highest return next year?", "unsupported"),
        ("Is Go more enjoyable than Ruby?", "unsupported"),
        ("What is the balance in our savings account?", "unsupported"),
        ("Summarize the document I uploaded this morning.", "unsupported"),
        ("Work out 12 percent of 900 and double the result.", "unsupported"),
        ("Show the opportunities in our Salesforce account.", "unsupported"),
        ("Which of my followers left yesterday?", "unsupported"),
        ("Will it snow in Toronto in 2099?", "unsupported"),
        ("How warm is it at the moment in Springfield?", "clarify"),
        ("Is a hot dog a sandwich?", "unsupported"),
        ("Predict the views on my next upload.", "unsupported"),
    ],
)
def test_no_request_for_unbound_or_non_record_tasks(settings, question, status):
    hosts = []

    def observe(request: httpx.Request) -> httpx.Response:
        hosts.append(request.url.host)
        return httpx.Response(503)

    settings.enable_ask = True
    app = create_app(settings, http_transport=httpx.MockTransport(observe), resolve_dns=False)
    with TestClient(app) as client:
        data = client.post("/v1/ask", json={"question": question}).raise_for_status().json()
    assert not hosts
    assert data["status"] == status and data["guidance"] and not data["calls"]


@pytest.mark.parametrize(
    "question",
    [
        "Show me open remote jobs.",
        "Find the federal awards for our supplier Acme Ltd.",
        "What is next week's weather in Madrid?",
        "Which company announced earnings last year?",
        "What was the price of copper in May 2022?",
    ],
)
def test_explicit_inputs_and_public_feeds_remain_available(question):
    assert boundary(question) is None


@pytest.mark.parametrize(
    ("question", "hint"),
    [
        ("I need the latest annual report from INTC", "form"),
        ("Which charity uses 127320987?", "register"),
    ],
)
def test_ask_identifies_missing_input_before_a_lookup(settings, question, hint):
    settings.enable_ask = True
    with TestClient(create_app(settings)) as client:
        result = client.post("/v1/ask", json={"question": question, "preview": True})
        report = result.raise_for_status().json()
        assert report["status"] == "clarify" and not report["calls"]
        assert hint in report["guidance"]


def test_named_register_takes_precedence_over_an_industry_word(settings):
    settings.enable_ask = True
    query = "What is the legal form of Nordfjord Bank ASA in the Norwegian company register?"
    with TestClient(create_app(settings)) as client:
        result = client.post("/v1/ask", json={"question": query, "preview": True})
        report = result.raise_for_status().json()
        assert report["status"] == "preview"
        first = report["calls"][0]
        assert first["provider"] == "brreg-enhetsregisteret"
        assert first["options"]["name"] == "Nordfjord Bank ASA"


def test_treasury_resolves_ambiguous_unit_by_country_before_lookup(settings):
    settings.enable_ask = True
    with TestClient(create_app(settings)) as client:
        for currency, country in (("kroner", "Denmark"), ("rupees", "India"), ("pesos", None)):
            subject = f"for {country} " if country else ""
            question = (
                f"What was the Treasury rate of exchange {subject}on March 31, 2019, "
                f"in {currency} per dollar?"
            )
            result = client.post("/v1/ask", json={"question": question, "preview": True})
            preview = result.raise_for_status().json()
            if country:
                assert preview["status"] == "preview"
                selected = preview["calls"][0]
                assert selected["provider"] == "treasury-fiscaldata"
                assert selected["options"]["country"] == country
                assert selected["options"]["end_date"] == "2019-03-31"
            else:
                assert preview["status"] == "clarify" and not preview["calls"]
