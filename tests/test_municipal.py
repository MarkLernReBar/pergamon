"""New York City licensed-business cohort: routing, filtering, denominators and follow-ups."""

import json
from datetime import timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon.app import create_app
from pergamon.config import Settings
from pergamon.federal import NEW_YORK, requested
from pergamon.intents import Route
from pergamon.intents.contractors import (
    BOROUGHS,
    IN_TERM,
    NYC,
    NYC_REGISTER,
    LicenseCohort,
    interpret,
)

HOME = "List New York City's active licensed home improvement contractors"
FEDERAL = HOME + " with federal government contracts"


def _plan(question: str = HOME) -> LicenseCohort:
    plan = interpret(question)
    assert isinstance(plan, LicenseCohort)
    return plan


def _license(account, number, name, street="701 AVENUE C", **changes):
    plan = _plan()
    row = {
        "id": number,
        "license_number": number,
        "account_number": account,
        "legal_name": name,
        "business_category": "Home Improvement Contractor",
        "license_type": "Premises",
        "license_status": "Ready for Renewal",
        "license_start_date": "2022-03-01T00:00:00.000",
        "expiration_date": (plan.as_of + timedelta(days=60)).isoformat() + "T00:00:00.000",
        "address_building": street.split(" ", 1)[0],
        "address_street_name": street.split(" ", 1)[1],
        "address_borough": "Brooklyn",
        "city": "BROOKLYN",
        "state": "NY",
        "zip_code": "11218",
    }
    return {**row, **changes}


def _sites(settings: Settings) -> Settings:
    settings.enable_ask = True
    assert settings.socrata_sites["new-york"] == NYC
    return settings


@pytest.mark.parametrize(
    ("question", "boroughs"),
    [
        (HOME, BOROUGHS),
        (
            "Which licensed home improvement contractors are in Queens or Staten Island?",
            ("Queens", "Staten Island"),
        ),
        ("active licensed home improvement businesses in the Bronx", ("Bronx",)),
    ],
)
def test_new_york_cohort_filters_trade_status_date_and_place(question, boroughs):
    plan = _plan(question)
    assert plan.market == "new-york" and plan.boroughs == boroughs
    assert plan.activity == "Home Improvement Contractor" and plan.local_only
    rows, total, active = plan.calls
    assert {c.options["site"] for c in plan.calls} == {"new-york"}
    assert {c.options["dataset_id"] for c in plan.calls} == {NYC_REGISTER}
    where = str(rows.options["where"])
    assert where == str(total.options["where"])
    assert "business_category='Home Improvement Contractor'" in where
    assert "license_status in('Active','Ready for Renewal')" in where
    assert f"lic_expir_dd >= '{plan.as_of}T00:00:00.000'" in where
    assert "address_borough in(" + ",".join(f"'{b}'" for b in boroughs) + ")" in where
    assert str(active.options["where"]) == where + " AND license_status='Active'"
    assert rows.options["order"] == "business_unique_id,license_nbr"
    assert rows.options["limit"] == 20
    assert "license_nbr as id" in str(rows.options["select"])
    assert "contact_phone" not in str(rows.options["select"])
    assert IN_TERM[0] in plan.scope and f"{plan.as_of}" in plan.scope


def test_nothing_the_user_typed_reaches_the_query_text():
    plan = _plan("Active licensed home improvement contractors in Queens'; DROP TABLE x --")
    assert plan.boroughs == ("Queens",)
    assert "DROP" not in json.dumps([c.options for c in plan.calls])


def test_a_borough_alone_selects_the_new_york_market_and_all_addresses_on_request():
    assert _plan("licensed home improvement contractors in Brooklyn").boroughs == ("Brooklyn",)
    broad = _plan("licensed home improvement contractors serving New York City")
    assert broad.boroughs == () and not broad.local_only
    assert "address_borough" not in str(broad.calls[0].options["where"])


@pytest.mark.parametrize(
    ("question", "outcome"),
    [
        ("licensed HVAC contractors in New York City", "unsupported"),
        ("licensed home improvement contractors in Chicago", "unsupported"),
        ("licensed home improvement contractors in Denver", "unsupported"),
        ("licensed home improvement contractors", "clarify"),
        ("expired home improvement contractors in New York City", "unsupported"),
        ("home improvement contractors in New York City as of 2019", "unsupported"),
        ("active home improvement contractors in New York State", "unsupported"),
    ],
)
def test_requests_the_register_cannot_answer_are_named_not_widened(question, outcome):
    route = interpret(question)
    assert isinstance(route, Route) and not isinstance(route, LicenseCohort)
    assert bool(route.unsupported) == (outcome == "unsupported")
    assert bool(route.clarify) == (outcome == "clarify")


def test_unrelated_wording_is_not_taken_for_a_license_question():
    assert interpret("best home improvement contractors") is None
    assert interpret("home improvement tips for the winter") is None


def test_chicago_hvac_routing_is_unchanged():
    plan = interpret("List Chicago's active commercial HVAC businesses")
    assert isinstance(plan, LicenseCohort) and plan.market == "chicago" and plan.boroughs == ()


def _service(settings, licenses, total, active, federal=None):
    calls = []

    def respond(req):
        calls.append(req)
        if req.url.host == "data.cityofnewyork.us":
            assert req.url.path.endswith(f"{NYC_REGISTER}.json")
            query = req.url.params
            select = query["$select"]
            if "count(distinct" in select:
                return httpx.Response(
                    200, json=[{"licenses": str(total[0]), "operators": str(total[1])}]
                )
            if select == "count(*) as licenses":
                assert "license_status='Active'" in query["$where"]
                return httpx.Response(200, json=[{"licenses": str(active)}])
            start = int(query["$offset"])
            return httpx.Response(200, json=licenses[start : start + int(query["$limit"])])
        assert req.url.host == "api.usaspending.gov", req.url
        return federal(req)

    api = TestClient(
        create_app(_sites(settings), http_transport=httpx.MockTransport(respond), resolve_dns=False)
    )
    return api, calls


def _licensed(n):
    return [_license(f"BA-{i:04d}", f"L{i:04d}", f"ACME REMODELING {i} INC") for i in range(n)]


def test_reads_one_row_per_business_with_cited_status_place_and_denominators(settings):
    licenses = [
        _license("BA-1", "L1", "Atlas Remodeling Inc", "10 MAIN ST"),
        _license("BA-1", "L2", "Atlas Remodeling Inc", "99 SIDE ST"),
        _license("BA-2", "L3", "Beacon Builders LLC", license_status="Active"),
    ]
    api, calls = _service(settings, licenses, (3, 2), 1)
    with api:
        report = api.post("/v1/ask", json={"question": HOME}).json()
    assert report["coverage"]["total"] == 2 and report["coverage"]["exhaustive"]
    first, second = report["rows"]
    assert first["key"] == "new-york:business:BA-1" and second["key"] == "new-york:business:BA-2"
    fields = first["fields"]
    assert fields["license_2_license_number"]["value"] == "L2"
    for name, expected in (
        ("legal_name", "Atlas Remodeling Inc"),
        ("license_number", "L1"),
        ("account_number", "BA-1"),
        ("license_status", "Ready for Renewal"),
        ("address_borough", "Brooklyn"),
        ("zip_code", "11218"),
    ):
        assert fields[name]["value"] == expected
        assert fields[name]["path"] == "facts." + name
        assert report["sources"][fields[name]["source"]]["call"]["provider"] == "socrata"
    assert "expiration_date" in fields and second["fields"]["license_status"]["value"] == "Active"
    notes = " ".join(report["coverage"]["limitations"])
    assert "1 of the 3 in-term licenses have publisher status Active" in notes
    # The two counts come before the rows so a small budget cannot hide the cohort size.
    assert [c.url.params["$select"][:5] for c in calls[:3]] == ["count", "count", "licen"]
    assert report["status"] == "complete" or all(not row["gaps"] for row in report["rows"])


def test_a_window_states_how_much_of_the_register_it_covers_and_how_to_continue(settings):
    licenses = _licensed(60)
    api, calls = _service(settings, licenses, (60, 60), 5)
    with api:
        report = api.post("/v1/ask", json={"question": HOME, "limit": 25}).json()
        again = api.post("/v1/ask", json={"question": HOME, "limit": 25}).json()
    assert len(report["rows"]) == 25 and report["status"] == "partial"
    assert report["coverage"]["total"] == 60 and not report["coverage"]["exhaustive"]
    note = next(x for x in report["coverage"]["limitations"] if x.startswith("Showing"))
    index = int(note.split("next_call of source ")[1].split(".")[0])
    assert note.startswith("Showing 25 of 60 operators (25 of 60 licenses)")
    assert report["sources"][index]["next_call"]["start"] == 5
    assert [r["key"] for r in report["rows"]] == [r["key"] for r in again["rows"]]
    # The window pages are the publisher's own offsets, never a client-side slice.
    pages = [c for c in calls if c.url.params["$select"].startswith("license_nbr as id")]
    offsets = [c.url.params["$offset"] for c in pages][:2]
    assert offsets == ["0", "20"]


def test_rows_that_break_the_requested_filter_are_excluded_and_counted(settings):
    plan = _plan()
    licenses = [
        _license("BA-1", "L1", "Valid Remodeling Inc"),
        _license("BA-2", "L2", "Expired Term Inc", expiration_date="2000-01-01T00:00:00.000"),
        _license("BA-3", "L3", "Wrong Trade Inc", business_category="Locksmith"),
        _license("BA-4", "L4", "Lapsed Inc", license_status="Expired"),
        _license("BA-5", "L5", "Elsewhere Inc", address_borough="Outside NYC"),
        _license("BA-6", "L6", "No Name", legal_name=""),
        _license("BA-1", "L1", "Valid Remodeling Inc"),
    ]
    api, _ = _service(settings, licenses, (1, 1), 0)
    with api:
        report = api.post("/v1/ask", json={"question": HOME}).json()
    assert [r["key"] for r in report["rows"]] == ["new-york:business:BA-1"]
    assert "Excluded duplicate or inconsistent license rows." in report["coverage"]["limitations"]
    assert report["status"] == "partial" and plan.as_of.isoformat() in report["coverage"]["scope"]


def test_unreadable_counts_leave_the_cohort_without_a_stated_denominator(settings):
    api, _ = _service(settings, _licensed(3), ("n/a", "n/a"), 0)
    with api:
        report = api.post("/v1/ask", json={"question": HOME}).json()
    assert "total" not in report["coverage"] and not report["coverage"]["exhaustive"]
    assert any("no stated denominator" in x for x in report["coverage"]["limitations"])
    assert report["status"] == "partial" and len(report["rows"]) == 3


def test_a_portal_site_pointing_elsewhere_is_reported_not_answered_from_it(settings):
    settings.enable_ask = True
    settings.socrata_sites = {**settings.socrata_sites, "new-york": "https://data.example.org"}
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(lambda r: pytest.fail(str(r.url))))
    ) as api:
        report = api.post("/v1/ask", json={"question": HOME}).json()
    assert report["status"] == "failed" and report["rows"] == []
    assert any("PERGAMON_SOCRATA_SITES" in x for x in report["coverage"]["limitations"])


def test_an_unconfigured_portal_returns_no_rows_and_makes_no_request(settings):
    settings.socrata_sites.pop("new-york")
    settings.enable_ask = True
    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(lambda r: pytest.fail(str(r.url))))
    ) as api:
        report = api.post("/v1/ask", json={"question": HOME}).json()
    assert report["status"] == "clarify" and not report.get("rows")
    assert "source configuration" in report["guidance"]


def _award(name, address, award_id="AWD-1"):
    return {
        "piid": award_id,
        "generated_internal_id": f"CONT_{award_id}",
        "Recipient Name": name,
        "recipient": {
            "recipient_name": name,
            "recipient_uei": "UEI123456789",
            "location": {
                "address_line1": address,
                "city_name": "BROOKLYN",
                "state_code": "NY",
                "zip5": "11218",
                "location_country_code": "USA",
            },
        },
        "period_of_performance": {"start_date": "2026-05-01", "end_date": "2026-09-30"},
        "awarding_agency": {"toptier_agency": {"name": "Department of Agriculture"}},
        "total_obligation": 12000.0,
    }


def test_federal_award_needs_the_recipient_street_and_searches_the_state(settings):
    awards = {
        "CONT_AWD-1": _award("QUICKER CONTRACTING LLC", "701 AVENUE C APT 6B"),
        "CONT_AWD-2": _award("OTHER REMODELING LLC", "5 ELSEWHERE ST", "AWD-2"),
    }
    bodies = []

    def federal(req):
        if req.url.path.endswith("/search/spending_by_award/"):
            body = json.loads(req.content)
            bodies.append(body)
            token = body["filters"]["recipient_search_text"][0]
            hits = [a for a in awards.values() if token.split()[0] in a["Recipient Name"]]
            return httpx.Response(
                200,
                json={
                    "results": [
                        {
                            "Award ID": a["piid"],
                            "Recipient Name": a["Recipient Name"],
                            "generated_internal_id": a["generated_internal_id"],
                        }
                        for a in hits
                    ],
                    "page_metadata": {"total": len(hits), "hasNext": False},
                },
            )
        return httpx.Response(200, json=awards[req.url.path.rstrip("/").rsplit("/", 1)[-1]])

    licenses = [
        _license("BA-1", "L1", "Quicker Contracting LLC", "701 AVENUE C"),
        _license("BA-2", "L2", "Other Remodeling LLC", "9 DIFFERENT AVE"),
        _license("BA-3", "L3", "Air Service LLC"),
    ]
    api, calls = _service(settings, licenses, (3, 3), 0, federal)
    assert requested(FEDERAL)
    with api:
        report = api.post("/v1/ask", json={"question": FEDERAL}).json()
    assert bodies and all(
        b["filters"]["recipient_locations"] == [{"country": "USA", "state": "NY"}] for b in bodies
    )
    by_name = {r["fields"]["legal_name"]["value"]: r for r in report["rows"]}
    won = by_name["Quicker Contracting LLC"]
    assert won["fields"]["federal_award"]["value"] == "AWD-1"
    assert won["fields"]["federal_award"]["confidence"] == "corroborated"
    assert won["links"]["federal_award"]["status"] == "match"
    assert "federal_award" not in won["gaps"]
    other = by_name["Other Remodeling LLC"]
    assert "federal_award" not in other["fields"] and other["gaps"]["federal_award"]
    gap = by_name["Air Service LLC"]["gaps"]["federal_award"]
    assert "distinctive company or industry word" in gap
    steps = report["coverage"]["investigations"]
    federal_step = steps["federal_awards"]
    assert federal_step["considered"] == 3 and federal_step["verified"] == 1
    assert (
        federal_step["checked"] < 3
        and len(federal_step["unchecked_keys"]) == 3 - federal_step["checked"]
    )
    assert "New York State recipients" in federal_step["universe"]
    assert "government_contract" not in won["fields"]
    # Municipal procurement is not searched. It is an explicit unknown for every operator.
    assert steps["municipal_awards"]["checked"] == 0
    assert all(r["gaps"]["municipal_award"] for r in report["rows"])
    assert {c.url.host for c in calls} == {"data.cityofnewyork.us", "api.usaspending.gov"}
    assert NEW_YORK.location == {"country": "USA", "state": "NY"}


def test_hiring_is_reported_unchecked_for_every_operator_and_no_employer_page_is_read(settings):
    api, calls = _service(settings, _licensed(4), (4, 4), 0)
    with api:
        report = api.post(
            "/v1/ask", json={"question": HOME + " and whether they are hiring"}
        ).json()
    step = report["coverage"]["investigations"]["hiring"]
    assert (step["considered"], step["checked"], step["verified"]) == (4, 0, 0)
    assert len(step["unchecked_keys"]) == 4
    assert all("careers directory" in r["gaps"]["hiring"] for r in report["rows"])
    assert "employer-pages" not in (report["coverage"]["possible_providers"] or [])
    assert {c.url.host for c in calls} == {"data.cityofnewyork.us"}
    assert report["status"] == "partial"


def test_a_federal_question_about_unlisted_addresses_is_an_explicit_unknown(settings):
    api, calls = _service(settings, _licensed(2), (2, 2), 0)
    with api:
        report = api.post(
            "/v1/ask",
            json={
                "question": "licensed home improvement contractors serving New York City "
                "with federal government contracts"
            },
        ).json()
    step = report["coverage"]["investigations"]["federal_awards"]
    assert step["checked"] == 0 and len(step["unchecked_keys"]) == 2
    assert all(r["gaps"]["federal_award"] for r in report["rows"])
    assert {c.url.host for c in calls} == {"data.cityofnewyork.us"}


def test_the_register_aliases_do_not_collide_with_other_selected_names():
    plan = _plan()
    select = str(plan.calls[0].options["select"]).split(",")
    aliases = [part.split(" as ")[-1] for part in select]
    assert len(aliases) == len(set(aliases)) and {"id", "license_number"} <= set(aliases)
