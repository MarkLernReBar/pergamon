"""Public prospect entry points, actual directory fixtures and identity controls."""

from __future__ import annotations

import csv
import io
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.cli import main
from pergamon.local import Local
from pergamon.prospect import _groups, _Listing, _row
from pergamon.research import Record
from pergamon.run import Pick
from pergamon.workflow_models import ProspectInputs
from pergamon.workflow_plans import workflow_intent

FIXTURES = Path(__file__).parent / "providers"
TASK = "Enrich Magnetic Ticket in Dallas, TX"
INPUTS = {"query": "Magnetic Ticket", "location": "Dallas, TX"}


def offline(request):
    pytest.fail(f"Unexpected publisher request to {request.url.host}")


def directory(request):
    domain = request.url.host.split(".")[1]
    assert domain in {"yellowpages", "allbiz", "bbb"}
    action = "search" if request.url.path == "/search" else "profile"
    if action == "profile":
        assert domain == "allbiz" and "magnetic-ticket" in request.url.path
    return httpx.Response(200, content=(FIXTURES / f"{domain}_{action}.html").read_bytes())


def test_prospect_plan_and_dates_are_offline(settings, capsys):
    with Local(
        settings=settings, transport=httpx.MockTransport(offline), resolve_dns=False
    ) as client:
        plan = client.agent({"query": TASK})
        assert plan.plan.handoff.skill == "pergamon-account-research"
        assert {c.provider for c in plan.preview.calls} == {"bbb", "allbiz", "yellowpages"}
        assert plan.preview.recipe.limit == 3
        assert plan.preview.recipe.inputs.query == INPUTS["query"]
        for q in ("Find plumbers in Austin, TX", "Prospect for plumbers in Austin, TX"):
            market = client.agent({"query": q})
            assert market.preview.recipe.inputs.mode == "market"
            assert market.preview.recipe.inputs.query == "plumbers"
        need = client.agent({"query": "Enrich Magnetic Ticket", "preview": False})
        assert need.status == "clarify" and "location" in need.plan.workflow.required
        for event, mode in (("new", "new_licenses"), ("relocated", "moves")):
            prompt = f"Find {event} retail food licenses in Chicago, IL"
            missing = client.agent({"query": prompt, "preview": False})
            assert missing.status == "clarify"
            assert set(missing.plan.workflow.required) == {"start_date", "end_date"}
            prepared = client.agent({"query": prompt + " from 2026-11-01 to 2026-11-30"})
            assert prepared.preview.recipe.inputs.mode == mode
            assert prepared.preview.recipe.inputs.query == "retail food"
            assert prepared.preview.calls[0].options["dataset_id"] == "r5kz-chrr"
        assert client.plan("Find jobs in Chicago, IL").workflow is None
        local_list = client.agent({"query": "Enrich the companies in this CSV", "preview": False})
        assert not local_list.run and not local_list.plan.calls
        assert "pergamon prospects FILE" in local_list.guidance
    assert main(["search", TASK]) == 0
    assert json.loads(capsys.readouterr().out)[0]["plan"]["workflow"]["name"] == "prospect"


def test_company_keeps_profile_contacts_with_citations_and_rejects_unrelated_cards(settings):
    calls = []

    def observe(request):
        calls.append(request)
        return directory(request)

    with Local(
        settings=settings, transport=httpx.MockTransport(observe), resolve_dns=False
    ) as client:
        result = client.agent(
            {"query": TASK, "preview": False, "inputs": {"website": "magticket.com"}}
        )
        assert result.status == "partial"
        assert len(calls) == 4
        assert all("magticket.com" not in str(call.url) for call in calls)
        [answer] = result.result.rows
        assert answer.directories == ["allbiz"]
        assert answer.listed_people == 9
        assert answer.facts["contact.1.roles"] == ["CEO"]
        assert result.result.prospect_totals.with_listed_email == 1
        detail = client.agent(result.citation).detail
        [row] = detail.rows
        person = row.fields["contact.1.emails"]
        assert person.confidence == "candidate"
        assert person.record_id == row.fields["contact.1.name"].record_id
        assert person.record_id != row.fields["title"].record_id
        assert person.path == "facts.emails"
        assert detail.sources[person.source].call.provider == "allbiz"
        [export] = csv.DictReader(io.StringIO(client.agent(result.export).csv))
        assert (
            json.loads(export["field_sources"])["contact.1.emails"]["record_id"] == person.record_id
        )
        assert "identity" in json.loads(export["missing_evidence"])
        assert len(calls) == 4
        other = client.agent(
            {"query": TASK, "preview": False, "inputs": {"website": "magticket.com.example"}}
        )
        assert other.status in ("empty", "unavailable")
        assert not other.export


def test_batch_preserves_input_status_and_failures(settings, tmp_path, capsys):
    path = tmp_path / "input.csv"
    path.write_text('id,name,location\nok,Magnetic Ticket,"Dallas, TX"\nmissing,Example,\n')
    output = tmp_path / "out.csv"
    assert main(["prospects", str(path), "--csv", str(output)]) == 0
    check = json.loads(capsys.readouterr().out)
    assert [r["status"] for r in check["rows"]] == ["preview", "failed"]
    assert not output.exists()
    with Local(
        settings=settings, transport=httpx.MockTransport(directory), resolve_dns=False
    ) as client:
        report = client.prospects(path, run=True)
    assert report.status == "partial"
    data = list(csv.DictReader(io.StringIO(report.csv())))
    assert [r["input_id"] for r in data] == ["ok", "missing"]
    assert (
        data[0]["input_status"] == "partial"
        and "contact.1.name" in data[0]["prospect_field_sources"]
    )
    assert data[1]["input_status"] == "failed" and "location" in data[1]["input_errors"]


@pytest.mark.parametrize(
    "inputs",
    [
        {"query": "test"},
        {**INPUTS, "mode": "market", "website": "example.com"},
        {**INPUTS, "mode": "new_licenses", "start_date": "2026-01-01", "end_date": "2026-01-02"},
        {**INPUTS, "location": "Chicago, IL", "mode": "moves"},
        {
            **INPUTS,
            "location": "Chicago, IL",
            "mode": "moves",
            "start_date": "2026-01-02",
            "end_date": "2026-01-01",
        },
        {**INPUTS, "start_date": "2026-01-01"},
    ],
)
def test_invalid_inputs_never_hit_a_publisher(settings, inputs):
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(offline), resolve_dns=False)
    ) as api:
        assert (
            api.post(
                "/v1/workflows/run", json={"workflow": "prospect", "inputs": inputs}
            ).status_code
            == 422
        )


def test_disagreement_is_cited_and_locations_stay_separate():
    def entry(idx, provider, address, number):
        record = Record(
            id=f"{provider}:branch",
            kind="organization",
            title="Lake Coffee",
            facts={
                "website": "https://lakecoffee.example",
                "headquarters": address,
                "phone": number,
            },
        )
        pick = Pick(idx, record)
        return _Listing(provider, pick, pick)

    main = "100 Main St, Austin, TX 78701"
    cards = [
        entry(0, "allbiz", main, "512-555-0101"),
        entry(1, "bbb", main, "512-555-0102"),
        entry(2, "yellowpages", "200 West Ave, Austin, TX 78703", "512-555-0102"),
    ]
    one, two = _groups(cards)
    assert len(one) == 2 and len(two) == 1
    result = _row(one, ProspectInputs(query="Lake Coffee", location="Austin, TX"))
    assert "phone" not in result.fields
    assert {c.source for c in result.conflicts["phone"]} == {0, 1}
    assert result.fields["website"].confidence == "corroborated"
    assert result.links["bbb"].status == "match"


def test_license_csv_compares_addresses_before_claiming_a_directory_match(settings, tmp_path):
    path = tmp_path / "licensed.csv"
    path.write_text(
        "row_key,title,city,state,address,event_date,license_id,account_number\n"
        "one,Magnetic Ticket & Label Corporation,Dallas,TX,8719 Diplomacy Row,2026-01-01,1,5\n"
        "two,Magnetic Ticket & Label Corporation,Dallas,TX,123 Other St,2026-01-02,2,6\n"
    )
    with Local(
        settings=settings, transport=httpx.MockTransport(directory), resolve_dns=False
    ) as client:
        data = client.prospects(path, run=True)
    a, b = csv.DictReader(io.StringIO(data.csv()))
    assert a["prospect_site_match"] == "match"
    assert b["prospect_site_match"] == "different"
    assert b["input_id"] == "two" and b["input_address"] == "123 Other St"
    assert b["input_status"] == "partial" and b["prospect_site_reason"]


def test_a_social_page_printed_as_website_stays_in_the_row() -> None:
    page = "https://www.facebook.com/examplebakery"
    facts = {"web_page": page, "website_note": "The printed site is a page on another site."}
    record = Record(id="allbiz:1", kind="organization", title="Example Bakery", facts=facts)
    pick = Pick(0, record)
    inputs = ProspectInputs(query="Example Bakery", location="Dayton, OH")
    row = _row([_Listing("allbiz", pick, pick)], inputs)
    assert row.fields["web_page"].value == page and "website" not in row.fields
    assert row.fields["website_note"].value == facts["website_note"]


CONDITIONS = """with at least 20 trucks|that use Zoho|over 50 staff|more than 20 trucks|hiring now
at least 20 trucks|and at least 20 trucks|without a website|founded after 2010|within 20 miles
where the owner is hiring|over $5 million in revenue|over twenty trucks|since 2010
around 20 employees|in business since 1990|20+ trucks
10-50 employees|50 or fewer employees|within a 20 mile radius
20 Vans Or More|20-mile radius
now hiring|family owned|no longer in business|veteran owned|no more than 50 employees
open on Sunday|offering financing|women-owned"""
MARKET = {"query": "roofers", "mode": "market"}


@pytest.mark.parametrize("tail", re.split(r"[|\n]", CONDITIONS))
@pytest.mark.parametrize("place", ["Dayton, OH", "Dayton OH", "Dayton, Ohio", "Dayton, OH 45402"])
def test_a_condition_behind_the_place_is_named(place: str, tail: str) -> None:
    """Searching without it would return firms that nobody has checked."""
    for inputs in ({}, {"location": "Dayton, OH"}):
        found = workflow_intent(f"Find roofers in {place} {tail}", dict(inputs), [])
        assert found is not None and found[1]["condition"] == tail, found


@pytest.mark.parametrize(
    "place",
    """Dayton, OH|Over-the-Rhine, Cincinnati, OH|Withee, WI|Dayton, OH 45402|Dayton, OH area|45402
Dayton, Ohio|Kansas City, MO|Virginia Beach, VA|Washington, DC|New York, NY|Delaware, OH|Indiana, PA
District 9, Houston, TX|Highway 6 South, Houston, TX|Ward 8 of Washington, DC|Pier 39 San Francisco
Dayton, OH and nearby|Dayton, OH and Columbus, OH|Kansas City|Virginia Beach|45402 and 45403
Manhattan, New York City|Westport, Kansas City|Oceanfront, Virginia Beach|Dayton, OH suburbs
Dayton, OH and the surrounding area|Dayton, OH (45402)|Dayton, OH, US|Dayton, OH and Cincinnati
New York state|Washington state
Detroit, 8 Mile Road|Spokane and Nine Mile Falls|San Francisco near 1500 Van Ness Ave
Detroit, 1000 Van Dyke Ave
Dayton, OH, USA|Dayton, OH near 45402|Brooklyn""".replace("\n", "|").split("|"),
)
def test_a_place_is_no_condition(place: str) -> None:
    one = workflow_intent(f"Enrich Acme Roofing in {place}", {}, [])
    assert one is not None and one[1]["location"] == place
    found = workflow_intent(f"Find roofers in {place}", {}, [])
    assert found is not None and found[1] == {**MARKET, "location": place}
    one = workflow_intent(f"Find roofers in {place} with phone numbers", {}, [])
    assert one is not None and one[1]["location"] == place and "condition" not in one[1]


@pytest.mark.parametrize("tail", ["with phone and website", "with phone numbers", "with websites"])
@pytest.mark.parametrize("subject", ["Enrich Acme Roofing", "Find roofers"])
def test_wanted_fields_behind_the_place_are_no_condition(subject: str, tail: str) -> None:
    found = workflow_intent(f"{subject} in Dayton, OH {tail}", {}, [])
    assert found is not None and found[1]["location"] == "Dayton, OH"
    assert "condition" not in found[1]


def test_the_plan_says_what_the_directories_cannot_check(settings) -> None:
    app = create_app(settings, resolve_dns=False)
    task = {"task": "Find roofers in Dayton, OH with at least 20 trucks"}
    with TestClient(app) as client:
        plan = client.post("/v1/plan", json=task).json()
    assert plan["question_status"] == "clarify" and not plan["calls"]
    assert "cannot check 'with at least 20 trucks'" in plan["guidance"]
