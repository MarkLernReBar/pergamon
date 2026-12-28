"""Shortened records say what they leave out and what was not read. Cases X1, X2, X5, X7 and X8.

The real adapters answer through the real gateway. The full answer is compared with its records.
"""

from __future__ import annotations

import io
import json
import re
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient
from providers.test_state_companies import Clock, Portal
from test_joint_notices import (
    AWARD_ID,
    BOTH,
    OLD,
    _changes,
    _fdic,
    _gleif,
    _notice,
    _spending,
    _staff,
    _tenders,
)
from test_joint_notices import Desk as Notices
from test_joint_quantities import _answers
from test_joint_registers import directories, register, row, table
from test_joint_reliability import BID, LA, NYC, Publisher, Source, gateway_for, http_for, rows
from test_register_facts import FINNISH, FRENCH, NORWEGIAN, RECALL, ROR, Desk, _bank

import pergamon.cli as cli
from pergamon import form_adv_lists, research
from pergamon.app import create_app
from pergamon.cache import MemoryCache
from pergamon.contracts import AdapterResult, ExecuteRequest
from pergamon.held import Held
from pergamon.http import HttpGateway
from pergamon.local import AsyncLocal
from pergamon.primitives import Organization
from pergamon.providers import (
    bulk_files,
    company_sites,
    sec_form_adv,
    sec_fulltext,
    state_companies,
)
from pergamon.providers.bulk_files import Memory
from pergamon.providers.finance_sources import FDICAdapter
from pergamon.providers.government import USAspendingAdapter
from pergamon.providers.licenses_sources import BusinessLicensesAdapter
from pergamon.providers.registries import GLEIFAdapter
from pergamon.providers.sales_sources import FmcsaCensusAdapter
from pergamon.providers.uk_tenders import UkTendersAdapter
from pergamon.research import (
    _NAMES_LENGTH,
    Evidence,
    RecordCall,
    RecordsRequest,
    Research,
    SourceResult,
    _compact,
    _not_shown,
)

PROVIDERS = Path(__file__).parent / "providers"
sys.path.append(str(PROVIDERS))
import test_credit_unions as unions  # noqa: E402
import test_rental_registers_national as national  # noqa: E402
import test_sec_form_adv as adv  # noqa: E402
import test_sec_fulltext as text  # noqa: E402

BIDS = {
    "provider": "public-procurement-bids",
    "capability": "bids.search",
    "options": {"notice_type": "solicitation", "limit": 5},
}


@pytest.fixture(autouse=True)
def no_waiting(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", staticmethod(lambda attempt: 0.0))


@pytest.mark.parametrize("found", [[BID], []])
def test_x5_records_with_one_publisher_down_are_partial_and_recover(settings, found) -> None:
    down = True

    def reply(request: httpx.Request) -> httpx.Response:
        if request.url.host == LA and down:
            return httpx.Response(503)
        return httpx.Response(200, json=found if request.url.host == NYC else [])

    app = create_app(
        settings, http_transport=httpx.MockTransport(Publisher(reply)), resolve_dns=False
    )
    with TestClient(app) as api:
        raw = api.post("/v1/scrape", json=BIDS).json()
        first = api.post("/v1/records", json={"calls": [BIDS]}).json()
        down = False
        second = api.post("/v1/records", json={"calls": [BIDS]}).json()
    assert raw["success"] and raw["partial"]
    # Without a row, one closed door leaves the question open. It is not an empty result.
    assert first["status"] == ("partial" if found else "failed")
    source = first["sources"][0]
    assert source["incomplete"] and "unknown" in source["limitations"]
    # The publisher that failed is named, and the call that can complete the answer is given.
    assert raw["data"]["warnings"][0] in source["limitations"]
    assert first["retry_calls"] == [source["call"]]
    assert second["status"] == ("complete" if found else "empty")
    assert not second["sources"][0]["incomplete"] and second["retry_calls"] == []


def test_x5_the_command_line_follows_the_retry_of_an_incomplete_answer(
    settings, monkeypatch, capsys
) -> None:
    down = True

    def reply(request: httpx.Request) -> httpx.Response:
        closed = request.url.host == LA and down
        return httpx.Response(503) if closed else httpx.Response(200, json=[])

    def web(config: Any) -> HttpGateway:
        return HttpGateway(config, transport=httpx.MockTransport(reply), resolve_dns=False)

    monkeypatch.setattr(cli, "Settings", lambda *a, **k: settings)
    monkeypatch.setattr(cli, "HttpGateway", web)
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(BIDS)))
    cli.main(["records", "-"])
    first = capsys.readouterr().out
    assert json.loads(first)["status"] == "failed"
    down = False
    monkeypatch.setattr("sys.stdin", io.StringIO(first))
    cli.main(["records", "-", "--follow", "retry"])
    assert json.loads(capsys.readouterr().out)["status"] == "empty"


async def test_x7_a_held_file_reports_when_it_was_read(settings, monkeypatch) -> None:
    memory = Memory()
    first_read = datetime.now(UTC) - timedelta(hours=20)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            return first_read

    publisher = Publisher(lambda request: httpx.Response(503))
    http = http_for(settings, publisher)

    async def load() -> int:
        reply = await http.get("https://example.org/file", allowed_hosts=("example.org",))
        return reply.status_code

    async def answer() -> AdapterResult:
        await memory.remember("file", load)
        return rows()

    gateway = gateway_for(settings, http, MemoryCache(), Source(answer))
    call = ExecuteRequest(provider="example-source", capability="rows.list", cache_ttl_seconds=0)
    broken = await gateway.execute(call, request_id="x7")
    assert broken.provenance.failed_reads == 1 and publisher.count() == 4
    # What was built from a failed read is held for minutes only. Then the file is read again.
    publisher.says(200)
    memory._kept.clear()
    with monkeypatch.context() as patch:
        patch.setattr(bulk_files, "datetime", Clock)
        read = await gateway.execute(call, request_id="x7")
    assert read.provenance.oldest_read_at is None and publisher.count() == 1
    later = await gateway.execute(call, request_id="x7")
    assert later.provenance.fetched_at == first_read and publisher.count() == 0
    await http.close()


# What the shortened records leave out


def left_out(source: SourceResult) -> list[str]:
    return source.not_shown.names if source.not_shown else []


async def test_x1_a_company_keeps_the_day_and_the_name_that_its_note_explains(
    settings, monkeypatch
) -> None:
    portal = Portal()
    monkeypatch.setattr(state_companies, "datetime", Clock)
    desk = Notices(settings, lambda http: state_companies.build_adapters(settings, http)[0], portal)
    asked = {"state": "CO", "name": "Aspen Rentals", "status": "any"}
    whole = await desk.execute("companies.search", **asked)
    short = await desk.records("companies.search", **asked)
    assert "name_match" in short.limitations and short.records
    assert short.records[0].facts["status_since"] == "2025-10-01"
    # The day on which the state last changed the table stands on the record too.
    assert short.records[0].facts["updated_at"].startswith("2026-12-24")
    keys = ("name_match", "status", "status_since", "status_label", "trade_names")
    for full, record in zip(whole.primitives, short.records, strict=True):
        assert full.attributes["name_match"]
        for key in keys:
            assert record.facts.get(key) == full.attributes.get(key)
        # Whatever else the source gave is in the record or named beside it.
        told = {*record.facts, *left_out(short), "business_id", "record_url", "name"}
        assert told >= {key for key, value in full.attributes.items() if value not in ("", [], {})}


async def test_x2_a_branch_and_its_head_office_differ_in_the_records(settings) -> None:
    desk = Notices(settings, GLEIFAdapter, _gleif())
    short = await desk.records(
        "lei-records.search", field="entity.legalName", query="Sample Trading Limited"
    )
    branch, head = (record.facts for record in short.records)
    assert (branch["entity_category"], head["entity_category"]) == ("BRANCH", "GENERAL")
    assert (branch["entity_status"], branch["registration_status"]) == ("ACTIVE", "LAPSED")
    assert branch["last_updated"] == "2024-05-06T07:08:09Z"
    assert branch["has_head_office_record"] is True


async def test_x2_a_note_explains_only_what_a_record_holds_or_names(settings) -> None:
    bank = await Notices(settings, FDICAdapter, _fdic(_staff)).records(
        "institutions.search", name="Sample State Bank"
    )
    facts = bank.records[0].facts
    assert "employees_as_of" in bank.limitations
    assert (facts["employees"], facts["employees_as_of"]) == (51, "2026-09-30")
    assert facts["name_match"]

    license_row = {
        "license_id": "1",
        "license_number": "77",
        "legal_name": "EXAMPLE MUFFLER INC.",
        "doing_business_as_name": "EXAMPLE MUFFLER",
        "address": "1 EXAMPLE ST",
        "city": "CHICAGO",
        "state": "IL",
        "license_status": "AAI",
        "expiration_date": "2099-01-15T00:00:00.000",
    }
    shop = await Notices(
        settings, BusinessLicensesAdapter, lambda _: httpx.Response(200, json=[license_row])
    ).records("businesses.search", site="chicago", query="Example Muffler")
    facts = shop.records[0].facts
    assert "name_match" in shop.limitations and facts["name_match"]
    assert (facts["license_number"], facts["license_status"]) == ("77", "AAI")
    assert facts["expiration_date"].startswith("2099-01-15")


async def test_x7_a_notice_keeps_its_changes_its_tax_and_its_link(settings) -> None:
    reason = "The deadline moved from 1 December to 11 December."
    moved = _notice("000201-2026", "2026-11-02T10:00:00Z", "2026-12-11T12:00:00Z", BOTH)
    moved["tender"]["amendments"] = [{"id": "1", "description": reason}]
    desk = Notices(settings, UkTendersAdapter, _tenders([moved], first=moved))
    whole = await desk.execute("notices.get", notice="000201-2026")
    short = await desk.records("notices.get", notice="000201-2026")
    facts = short.records[0].facts
    assert reason in json.dumps(whole.data["notice"]["changes"])
    assert facts["changes"] == whole.data["notice"]["changes"]
    assert (facts["value"], facts["value_including_vat"]) == (100_000, 120_000)
    assert facts["value_is_with_vat"] is False and facts["is_newest_notice"] is True
    # The rest is named once for the source, not on each record.
    assert "ocid" in left_out(short) and "ocid" not in facts
    assert whole.primitives[0].attributes["ocid"]


async def test_x7_a_found_notice_links_to_its_full_text(settings) -> None:
    adapter = UkTendersAdapter(http_for(settings, Publisher()))
    for ref in ("uk-find-a-tender:000201-2026", "uk-find-a-tender:000201-2026:AWARD-1"):
        item = Organization(id=ref, provider="uk-find-a-tender", title="Repairs", name="Repairs")
        for capability in ("tenders.search", "awards.search", "notices.get"):
            call = RecordCall(provider="uk-find-a-tender", capability=capability)
            detail = _compact(call, item).detail
            if capability == "notices.get":
                assert detail is None
                continue
            assert detail.options == {"notice": "000201-2026"}
            adapter.capability(detail.capability).input_model.model_validate(detail.options)
    # The numbers above have the form that the adapter gives.
    desk = Notices(settings, UkTendersAdapter, _tenders([OLD]))
    whole = await desk.execute("notices.get", notice=OLD["id"])
    assert whole.primitives[0].id == "uk-find-a-tender:000201-2026"


async def test_x7_an_award_record_says_when_the_award_last_changed(settings) -> None:
    desk = Notices(settings, USAspendingAdapter, _spending(_changes()))
    short = await desk.records("awards.get", award_id=AWARD_ID)
    assert short.records[0].facts["last_modified_date"] == "2026-06-07"
    assert "modifications" not in short.records[0].facts
    asked = await desk.records("awards.get", award_id=AWARD_ID, include_modifications=True)
    assert asked.records[0].facts["modifications"][0]["date"] == "2026-06-07"


async def test_x1_a_row_that_only_lacks_a_wanted_fact_is_told_in_the_records(settings) -> None:
    # Already correct for the reader. The note of the adapter reaches it.
    site = table([row(1), row(2)])
    desk = directories(settings, site, register())
    asked = {"directories": ["ex-pools"], "query": "Example1 Pools", "needs": ["website"]}
    whole = await desk.execute("listings.search", **asked)
    _, short = await desk.short("listings.search", **asked)
    assert whole.data["directories"][0]["left_out"] and short.status == "empty"
    assert "lack a fact you asked for (website)" in short.limitations


def example(**facts: Any) -> Organization:
    return Organization(
        id="example-source:1",
        provider="example-source",
        title="Example LLC",
        name="Example LLC",
        url="https://example.org/1",
        identifiers={"number": "77"},
        headquarters="1 Example Road",
        attributes=facts,
    )


async def read_example(settings, answer: AdapterResult, **call: Any) -> Evidence:
    http = http_for(settings, Publisher())
    gateway = gateway_for(settings, http, MemoryCache(), Source(lambda: answer))
    request = RecordCall(provider="example-source", capability="rows.list", **call)
    return await Research(gateway._registry, gateway, 10).read(
        RecordsRequest(calls=[request], limit=20), "test"
    )


async def test_x3_a_short_fleet_record_keeps_only_the_kinds_with_a_filed_count(settings) -> None:
    settings = settings.model_copy(update={"socrata_app_token": "free-token"})
    base = {"power_units": "30", "truck_units": "30", "status_code": "A"}
    carriers = [
        {**base, "dot_number": "1", "legal_name": "EXAMPLE A", "owntruck": "4", "owntract": "0"},
        {**base, "dot_number": "2", "legal_name": "EXAMPLE B"},
    ]
    desk = Notices(
        settings,
        lambda http: FmcsaCensusAdapter(settings, http),
        lambda _: httpx.Response(200, json=carriers),
    )
    whole = await desk.execute("carriers.search", state="OH")
    short = await desk.records("carriers.search", state="OH")
    filed, blank = (record.facts for record in short.records)
    # A filed zero is a count. A blank beside a count stays null.
    assert filed["equipment"] == {
        "straight_trucks": {"owned": 4, "term_leased": None, "trip_leased": None},
        "truck_tractors": {"owned": 0, "term_leased": None, "trip_leased": None},
    }
    assert "equipment" not in blank and "straight_trucks" not in blank
    assert blank["total_trucks"] == 30
    # What a missing kind means is said once for the source, and nothing claims that it was given.
    told = short.model_dump_json(exclude_none=True)
    assert told.count("Left out of equipment: each group") == 1
    assert "unknown, not zero" in short.limitations
    assert "equipment" not in left_out(short)
    # These two notes differ, so each record keeps its own.
    assert "does not mean zero" in filed["counts_note"] and "holds no count" in blank["counts_note"]
    # The full answer keeps every kind.
    for item in whole.primitives:
        assert len(item.attributes["equipment"]) == 13


async def test_x3_a_note_that_every_record_repeats_is_said_once(settings) -> None:
    def monthly(request: httpx.Request) -> httpx.Response:
        rows = [
            {"dot_number": str(n), "legal_name": f"EXAMPLE {n}", "nbr_power_unit": str(n)}
            for n in range(1, count + 1)
        ]
        return httpx.Response(200, json={} if "/api/views/" in request.url.path else rows)

    for count in (1, 3):
        desk = Notices(settings, lambda http: FmcsaCensusAdapter(settings, http), monthly)
        whole = await desk.execute("carriers.search", state="OH")
        note = whole.data["carriers"][0]["counts_note"]
        short = await desk.records("carriers.search", state="OH")
        assert len(short.records) == count and "cannot show how many are trucks" in note
        assert short.model_dump_json().count(note) == 1
        assert (note in short.limitations) == (count > 1)
        assert "counts_note" not in left_out(short)


async def test_x3_the_most_common_note_is_said_once_and_the_others_stay(
    settings, monkeypatch
) -> None:
    monkeypatch.setitem(research._SOURCE_FACTS, "example-source", ("counts_note",))
    items = [example(counts_note=note) for note in ("Blank.", "Filed.", "Blank.", "Blank.")]
    source = (await read_example(settings, rows(primitives=items))).sources[0]
    assert [one.facts.get("counts_note") for one in source.records] == [None, "Filed.", None, None]
    assert source.limitations == "For each record without its own counts_note: Blank."
    # A record without any note would seem to have the common one, so then each keeps its own.
    source = (await read_example(settings, rows(primitives=[*items, example()]))).sources[0]
    assert [one.facts.get("counts_note") for one in source.records][:2] == ["Blank.", "Filed."]
    assert source.limitations is None


async def test_x3_a_group_without_a_value_is_left_out_for_every_source(settings) -> None:
    blank = {"low": None, "high": None}
    facts = {
        "kept": {"a": blank, "b": {"low": 0, "high": None}, "c": {}, "d": [], "e": None},
        "listed": [{"range": blank, "name": "x"}, blank],
        "wages": blank,
    }
    call = RecordCall(provider="example-source", capability="rows.list")
    record = _compact(call, example(**facts), tuple(facts))
    assert record.facts["kept"] == {"b": {"low": 0, "high": None}, "c": {}, "d": [], "e": None}
    # A place in a list has a meaning, so the list keeps its length.
    assert record.facts["listed"] == [{"name": "x"}, blank]
    assert "wages" not in record.facts and record.shortened == []


async def test_x5_a_page_without_a_match_still_leads_to_the_next(settings, monkeypatch) -> None:
    """Both SEC searches check what they read, so the first part can hold no match."""
    settings = settings.model_copy(update={"contact_email": "data@example.org"})
    monkeypatch.setattr(form_adv_lists, "LEAST_ADVISERS", 1)
    monkeypatch.setattr(sec_form_adv, "_MOST_REPORTS", 4)
    firms = [adv.firm(n, f"Sample Capital {n}", n * 10**8, n * 10**8) for n in range(20, 25)]

    def lists(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("manifest.json"):
            return httpx.Response(200, json=adv.INDEX)
        if request.url.path.endswith(".xml.gz"):
            return httpx.Response(200, content=adv.feed(firms))
        number = int(request.url.path.rsplit("/", 1)[1].removesuffix(".pdf"))
        kind = "private_equity" if number == 20 else "hedge"  # The last one of the list.
        fund = adv.fund(1000000 + number, f"Sample Fund {number}", kind, "$ 5,000,000")
        return httpx.Response(200, content=adv.report([fund], crd=number))

    hits = [text.hit(number) for number in range(350)]
    hits.append(text.hit(999, **text.other("Quiet Example Inc", "0000000077")))

    def search(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=text.payload(hits, int(request.url.params["from"])))

    fulltext = {"query": "Harbor", "exclude_cik": "1482541", **text.WINDOW}
    for build, handle, capability, options, title in (
        (
            sec_form_adv.SecFormAdvAdapter, lists, "advisers.search",
            {"fund_type": "private_equity"}, "Sample Capital 20",
        ),
        (
            lambda config, http: sec_fulltext.build_adapters(config, http)[0], search,
            "filings.search", fulltext, "Quiet Example Inc",
        ),
    ):
        http = http_for(settings, Publisher(handle))
        gateway = gateway_for(settings, http, MemoryCache(), build(settings, http))
        reader = Research(gateway._registry, gateway, 30)
        provider = gateway._registry.all()[0].provider_id
        call = RecordCall(provider=provider, capability=capability, options=options)
        first = await reader.read(RecordsRequest(calls=[call]), "x5")
        assert first.record_count == 0 and len(first.next_calls) == 1
        assert "next_call goes on" in first.sources[0].limitations
        last = await reader.read(RecordsRequest(calls=first.next_calls), "x5")
        assert title in last.sources[0].records[0].title and last.next_calls == []
        await http.close()


async def test_x8_the_mark_names_each_dropped_field_once_and_nothing_that_is_shown(
    settings,
) -> None:
    items = [
        example(
            Headquarters="1 Example Road", legal="Example LLC", number="77", empty="", none=None,
            homes_owned=0, homes_managed=40, is_branch=False,
        ),
        example(homes_managed=41, sites=2),
    ]
    note = "homes_managed counts homes of others. The rest is under not_searched."
    answer = rows(primitives=items)
    answer.data = {"rows": [{"unrelated_key": 1}], "not_searched": {"b": "down"}, "note": note}
    evidence = await read_example(settings, answer)
    source = evidence.sources[0]
    # Names that the note explains come first. Zero and false are facts. Empty values are not.
    assert left_out(source)[:2] == ["homes_managed", "not_searched"]
    assert left_out(source)[2:] == ["homes_owned", "is_branch", "sites"]
    assert "execute" in source.not_shown.read and source.not_shown.more is None
    assert all(record.shortened == [] for record in source.records)
    # It says no value, and it is said once for the source.
    assert evidence.model_dump_json(exclude_none=True).count('"sites"') == 1

    # A brief page and a saved answer carry it too, and an answer without a gap has no mark.
    page = Held(evidence).page()
    assert page["sources"][0]["not_shown"]["names"] == left_out(source)
    assert Evidence.model_validate_json(evidence.model_dump_json()) == evidence
    whole = await read_example(settings, rows(primitives=[example()]))
    assert "not_shown" not in whole.model_dump(exclude_none=True)["sources"][0]


def test_x8_the_mark_stays_short_for_a_very_wide_row() -> None:
    wide = example(**{f"column {n} {'x' * (n % 40)}": n for n in range(400)}, **{"y" * 900: 1})
    call = RecordCall(provider="example-source", capability="rows.list")
    mark = _not_shown({}, [wide], [_compact(call, wide)], None)
    assert mark is not None and mark.more is not None
    assert len(mark.names) + mark.more == 401
    assert len(json.dumps(mark.names)) <= _NAMES_LENGTH + 10
    # A name is whole or not there. A cut name could not be looked up.
    assert set(mark.names) <= set(wide.attributes)


async def test_x8_the_mark_names_what_only_the_row_has(settings) -> None:
    """A row can hold more than its record. A value that the record shows under another name is
    not left out, and the row of another record says nothing about this one."""
    whole = {
        "company": "Example LLC",
        "number": 77,
        "page_url": "https://example.org/1",
        "seat": "1 Example Road",
        "county": "Lane",
        "built": 1999,
        "closed": False,
        "blank": None,
        "codes": [{"code": "77"}],
        "naics": [{"code": "531311"}],
        "counts_note": "Said once.",
    }
    other = {"company": "Other LLC", "number": 78, "page_url": "https://example.org/2", "odd": "x"}
    answer = rows(primitives=[example()])
    covers = "Homes with rent limits only"
    answer.data = {"covers": covers, "note": "Said once.", "rows": [other, whole]}
    source = (await read_example(settings, answer)).sources[0]
    assert left_out(source) == ["county", "built", "closed", "naics"]
    # What the whole list covers is no field of a row, so it is told as a limit.
    assert source.limitations == "Homes with rent limits only. Said once."
    # A row that shares nothing with the record is not taken for its row.
    answer.data = {"rows": [other]}
    assert left_out((await read_example(settings, answer)).sources[0]) == []


async def test_x8_the_whole_answer_is_not_the_row_of_a_record_in_its_list(settings) -> None:
    """The place and the role stand in the answer, in the row and in the record."""
    full, short = await _answers(
        settings, national.hud, "rental-managers", "managers.search",
        registry="hud-multifamily", place="Otherton TX",
    )  # fmt: skip
    [manager] = full.data["managers"]
    # What stands beside the list is shown or told. The row is what a record can lose.
    assert manager["phones"] and manager["offices"]
    assert {"phones", "offices"} <= {*left_out(short)}
    assert {*left_out(short)} <= manager.keys()

    # An answer that is one record keeps its own fields in the mark, also beside a list.
    answer = rows(primitives=[example()])
    answer.data = {
        "company": "Example LLC", "number": 77, "built": 1999, "seat": {"number": 77},
        "opened": "2006-06-01", "sites": [{"number": 77, "town": "Lima"}],
    }  # fmt: skip
    source = (await read_example(settings, answer)).sources[0]
    assert left_out(source) == ["built", "opened", "sites"]
    answer.primitives[0].published_at = datetime(2006, 6, 1, tzinfo=UTC)
    source = (await read_example(settings, answer)).sources[0]
    assert left_out(source) == ["built", "sites"], "The date is shown with its time"


SOCIAL = "https://www.instagram.com/example"
TWO_SITES = "http://www.example.com http://www.example.net"


def directory_pages(request: httpx.Request) -> httpx.Response:
    """One profile on each of the three directories. It prints two websites as one text."""
    if request.url.host == "www.allbiz.com":
        page = (PROVIDERS / "allbiz_profile.html").read_text()
        page = re.sub(r'(\\"website\\":\\")[^"\\]*', lambda hit: hit[1] + TWO_SITES, page)
    else:
        business = {"@type": "LocalBusiness", "name": "Example 1", "url": TWO_SITES}
        page = f'<script type="application/ld+json">{json.dumps(business)}</script>'
    return httpx.Response(200, text=page)


PROFILES = {
    "allbiz": "https://www.allbiz.com/business/example-1",
    "bbb": "https://www.bbb.org/us/tx/austin/profile/floors/example-1-0825-1000",
    "yellowpages": "https://www.yellowpages.com/austin-tx/mip/example-1",
}


@pytest.mark.parametrize(
    ("provider", "capability", "options", "reply", "kept"),
    [
        (
            "brreg-enhetsregisteret", "companies.get", {"organisation_number": "900000001"},
            NORWEGIAN | {"hjemmeside": SOCIAL},
            {"status", "status_note", "winding_up", "winding_up_since", "forced_dissolution"}
            | {"web_page"},
        ),
        (
            "fr-recherche-entreprises", "companies.get", {"siren": "100000009"},
            {"results": [FRENCH]},
            {"status", "status_note", "establishments", "establishments_open"}
            | {"head_office_status", "head_office_closed_on"},
        ),
        (
            "finland-prh", "companies.search", {"name": "x"},
            {"companies": [FINNISH | {"companySituations": [{"type": "SELTILA"}]}]},
            {"status", "proceedings"},
        ),
        (
            "cpsc", "recalls.search", {"start_date": "2026-01-02", "end_date": "2026-01-02"},
            [RECALL], {"units_as_printed", "units", "firms", "companies", "last_published"},
        ),
        ("fdic-banks", "institutions.get", {"cert": 1}, _bank(SOCIAL), {"web_page"}),
        ("fdic-banks", "institutions.get", {"cert": 1}, _bank("ask us"), {"website_text"}),
        (
            "ror", "organizations.get", {"ror_id": "0abcdefg1"},
            ROR | {"links": [{"type": "website", "value": SOCIAL}]}, {"web_page"},
        ),
        (
            "uk-findthatcharity", "organizations.get", {"orgid": "GB-CHC-100000"},
            {"name": "Example Trust", "url": SOCIAL}, {"web_page"},
        ),
        *(
            (name, "profiles.get", {"url": url}, directory_pages, {"website_text"})
            for name, url in PROFILES.items()
        ),
    ],
)  # fmt: skip
async def test_x1_a_record_keeps_the_state_the_numbers_and_the_printed_website(
    settings, provider, capability, options, reply, kept
) -> None:
    desk = Desk(settings)
    desk.reply = reply
    whole = await desk.ask(provider, capability, **options)
    call = RecordCall(provider=provider, capability=capability, options=options)
    read = await Research(desk.registry, desk.gateway, 10).read(
        RecordsRequest(calls=[call], limit=20), "test"
    )
    await desk.http.close()
    full, record = whole.primitives[0], read.sources[0].records[0]
    assert {name for name in kept if full.attributes.get(name) is not None} == kept
    assert {name: record.facts.get(name) for name in kept} == {
        name: full.attributes[name] for name in kept
    }


async def test_x1_every_source_can_say_what_stands_in_place_of_a_website(settings) -> None:
    said = {"web_page": SOCIAL, "website_text": "ask us", "website_note": "Printed as text."}
    source = (await read_example(settings, rows(primitives=[example(**said)]))).sources[0]
    assert source.records[0].facts.items() >= said.items() and left_out(source) == []


async def test_x1_a_record_keeps_a_website_that_the_register_cut_off(settings, monkeypatch) -> None:
    monkeypatch.setattr(unions.credit_unions, "_today", lambda: date(2027, 1, 4))
    cut = unions.unit(40, 4001, "EXAMPLE", A891="http://www.placeholdercreditunionxx")
    site = unions.Site(q2026_09=unions.archive([cut], []))
    desk = Notices(settings, lambda http: unions.build_adapters(settings, http)[0], site)
    short = await desk.records("institutions.search", name="example")
    facts = short.records[0].facts
    assert facts["website_as_published"] == cut["A891"] and "website" not in facts
    assert facts["website_note"]


async def test_x8_a_register_property_names_its_county_year_and_kind_of_owner(settings) -> None:
    home = ["Example Homes LLC", "Elm", "elm_1", "1 Elm Way", "Exampleville", "97000", "Lane"]
    kind = ["Single Site", "Active", "Multi-Family Residential Rental", "1999", "Non-Profit", "30"]

    def oregon(request: httpx.Request) -> httpx.Response:
        chosen = request.url.params["$query"].partition(" where ")[0].partition(" order by ")[0]
        names = [part.rpartition(" as ")[2] for part in chosen[len("select ") :].split(", ")]
        lines = "\n".join(",".join(cells) for cells in (names, [*home, *kind]))
        return httpx.Response(200, text=lines)

    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(oregon), resolve_dns=False
    ) as local:
        call = RecordCall(
            provider="rental-managers",
            capability="managers.properties",
            options={"registry": "oregon", "manager": "Example Homes LLC"},
        )
        source = (await local.read_records(call)).sources[0]
    assert source.records and {"county", "year_built", "owner_type"} <= {*left_out(source)}
    assert "Market-rate buildings are not in it" in source.limitations


def test_x8_a_home_is_not_taken_for_the_company_above_it() -> None:
    """The candidate shares more plain values with the home than the row of the home does."""
    home = Organization(
        id="r:1",
        provider="rental-managers",
        title="12 Elm Street",
        name="12 Elm Street",
        attributes={"manager": "Example Homes LLC", "role": "owner", "city": "Exampleville"},
        location="12 Elm Street, Exampleville",
    )
    company = {"manager": "Example Homes LLC", "role": "owner", "offices": ["Elsewhere"]}
    data = {
        "candidates": [company],
        "properties": [
            {"address": "12 Elm Street", "city": "Exampleville", "tier": "Tier 2", "floors": 3}
        ],
    }
    call = RecordCall(provider="rental-managers", capability="managers.properties")
    left = research._not_shown(data, [home], [research._compact(call, home)], None)
    assert left is not None and {"tier", "floors"} <= {*left.names} and "offices" not in left.names


# The page of a saved answer

CLAIMS = {
    "provider": "company-site",
    "capability": "claims.read",
    "options": {"domain": "acme.example"},
}
FLEETS = {
    "provider": "fmcsa-fleets",
    "capability": "carriers.search",
    "options": {"state": "OH"},
}
TREES = {
    "provider": "industry-directories",
    "capability": "listings.search",
    "options": {"directories": ["seattle-tree-service-providers"], "industry": "tree services"},
}


def trees(request: httpx.Request) -> httpx.Response:
    listed = [
        {
            "assigned_tsp_number": f"TSP-{number}",
            "business_name": f"EXAMPLE{number} TREE CARE LLC",
            "company_address": f"{number} EXAMPLE ST, Seattle, 98101",
            "status": "Active",
            "expiration_date": "2099-06-30T00:00:00.000",
            "phone_number": "206-555-0100",
            **({"website": site} if site else {}),
        }
        for number, site in enumerate(
            (None, "https://example.org/", "https://www.facebook.com/example"), 1
        )
    ]
    if "count(*)" in request.url.params.get("$select", ""):
        return httpx.Response(200, json=[{"total": str(len(listed))}])
    return httpx.Response(200, json=listed)


def fleets(request: httpx.Request) -> httpx.Response:
    base = {
        "phy_state": "OH",
        "phy_city": "DAYTON",
        "status_code": "A",
        "hm_ind": "N",
        "mcs150_date": "20260809 0000",
        "dba_name": "EXAMPLE DBA",
        "phone": "9375550123",
        "total_drivers": "31",
        "total_cdl": "30",
        "safety_rating": "S",
        "mcs150_mileage": "900000",
        "mcs150_mileage_year": "2025",
        "add_date": "19990101",
    }
    held = [
        {"owntruck": "4", "trmtruck": "26", "power_units": "30", "truck_units": "30"},
        {"power_units": "22", "truck_units": "22"},
    ]
    return httpx.Response(
        200,
        json=[
            {**base, "dot_number": str(number), "legal_name": f"EXAMPLE {number}", **counts}
            for number, counts in enumerate(held, 9000001)
        ],
    )


def site(home: str, about: str) -> Any:
    filler = "<p>Read on to learn how a visit is planned and what happens after it.</p>" * 8

    def answer(request: httpx.Request) -> httpx.Response:
        said = {"/": home, "/about": about}.get(request.url.path)
        if said is None:
            return httpx.Response(404, html="<h1>Not found</h1>")
        page = f"<title>Example</title><a href='/about'>About us</a><main>{said}{filler}</main>"
        return httpx.Response(200, html=f"<html><body>{page}</body></html>")

    return answer


LOCATIONS = site("<p>We have 14 locations.</p>", "<p>We operate 8 locations.</p>")
HOMES = site(
    "<p>We own 300 apartment units.</p><p>We manage 900 apartment units for other owners.</p>",
    "<p>Our Dayton office manages 220 units.</p>",
)


@pytest.mark.parametrize(
    ("call", "publisher", "needed"),
    [
        pytest.param(TREES, trees, {"website", "web_page", "license", "location"}, id="x1"),
        pytest.param(
            FLEETS,
            fleets,
            {"equipment", "counts_note", "counts_filed", "usdot_status", "total_trucks"}
            | {"power_units", "straight_trucks", "headquarters", "phone"},
            id="x3",
        ),
        pytest.param(CLAIMS, LOCATIONS, {"metric", "value", "dimensions"}, id="x4"),
        pytest.param(CLAIMS, HOMES, {"metric", "value", "dimensions"}, id="x8"),
    ],
)
async def test_the_page_of_a_saved_answer_keeps_the_facts_that_matter(
    settings, monkeypatch, call, publisher, needed
) -> None:
    monkeypatch.setattr(company_sites, "_GAP", 0.0)
    # The first call loads the list of directories, which takes long on a busy machine.
    more = {"socrata_app_token": "free-token", "request_timeout_seconds": 20}
    settings = settings.model_copy(update=more)
    async with AsyncLocal(
        settings=settings, transport=httpx.MockTransport(publisher), resolve_dns=False
    ) as local:
        task = {"query": "workflow monitor", "inputs": {"calls": [call]}, "limit": 20}
        reply = await local.agent({**task, "preview": False})
        saved = await local.agent(
            {"topic": "session", "query": reply.session, "inputs": {"part": "report"}}
        )
    assert reply.result.rows and len(reply.result.rows) == len(saved.report.rows)
    given: set[str] = set()
    for shown, row_ in zip(reply.result.rows, saved.report.rows, strict=True):
        held = {name: cell.value for name, cell in row_.fields.items()}
        given |= held.keys() & needed
        for name in held.keys() & needed:
            assert shown.facts[name] == held[name], name
        named = {*shown.not_shown.names} if shown.not_shown else set()
        assert held.keys() == {*shown.facts, *named} | (held.keys() & {"id", "title", "url"})
    assert given == needed, "The case holds every fact that it is about"
    if call is CLAIMS:
        told = [row.facts["dimensions"] for row in reply.result.rows]
        assert all({"unit", "relation", "scope", "status", "low", "high"} <= {*one} for one in told)
        if publisher is LOCATIONS:
            assert all(one["disagrees_with"] for one in told)
        else:
            assert {one["relation"] for one in told} >= {"owned", "managed"}
