"""Notices, awards, legal entities, bank offices and places keep what their publisher says.

The real adapters answer through the real gateway and the short records that agents read. Cases X1,
X2, X5 and X7: a branch is not its head office, an old notice is not the newest one, a place keeps
its state, and one failed read never takes away what was already read.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from pergamon.cache import MemoryCache
from pergamon.config import Settings
from pergamon.contracts import ExecuteRequest, ExecuteResponse
from pergamon.errors import ResourceNotFound
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.manifest import DeclarativeAdapter, load_manifests
from pergamon.primitive_mappers import build_primitive_mappers
from pergamon.providers.finance_sources import FDICAdapter
from pergamon.providers.government import USAspendingAdapter
from pergamon.providers.registries import GLEIFAdapter
from pergamon.providers.uk_tenders import UkTendersAdapter
from pergamon.registry import ProviderRegistry
from pergamon.research import RecordCall, RecordsRequest, Research, SourceResult

Json = dict[str, Any]
Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _no_waits(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)


class Desk:
    """One provider behind the gateway, read whole and read as short records."""

    def __init__(self, settings: Settings, build: Callable[[HttpGateway], Any], site: Handler):
        self.asked: list[httpx.Request] = []

        def seen(request: httpx.Request) -> httpx.Response:
            self.asked.append(request)
            return site(request)

        http = HttpGateway(settings, transport=httpx.MockTransport(seen), resolve_dns=False)
        adapter = build(http)
        self.provider = adapter.provider_id
        registry = ProviderRegistry([adapter])
        self.gateway = Gateway(
            settings=settings,
            registry=registry,
            http=http,
            cache=MemoryCache(),
            primitive_mappers=build_primitive_mappers(),
        )
        self.research = Research(registry, self.gateway, 10)

    async def execute(self, capability: str, **options: Any) -> ExecuteResponse:
        request = ExecuteRequest(provider=self.provider, capability=capability, options=options)
        return await self.gateway.execute(request, request_id="test")

    async def records(self, capability: str, **options: Any) -> SourceResult:
        call = RecordCall(provider=self.provider, capability=capability, options=options)
        read = await self.research.read(RecordsRequest(calls=[call], limit=20), "test")
        return read.sources[0]


# How a second read can fail. The first four are refusals, the last two are replies in no known
# shape and a connection that never answers.
def _timeout(request: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("slow", request=request)


FAILURES: dict[str, Handler] = {
    "403": lambda _: httpx.Response(403, text="no"),
    "404": lambda _: httpx.Response(404, json={}),
    "429": lambda _: httpx.Response(429, headers={"Retry-After": "120"}, text="slow down"),
    "500": lambda _: httpx.Response(500, text="down"),
    "not json": lambda _: httpx.Response(200, text="<html>Sign in</html>"),
    "other shape": lambda _: httpx.Response(200, json={}),
    "timeout": _timeout,
}
failures = pytest.mark.parametrize("failure", FAILURES)


# ------------------------------------------------------------------------- Find a Tender

OCID = "ocds-h6vhtk-0abc12"


def _notice(number: str, when: str, deadline: str | None, value: Json) -> Json:
    return {
        "id": number,
        "ocid": OCID,
        "date": when,
        "tag": ["tender"] if deadline else ["award", "contract"],
        "buyer": {"id": "GB-PPON-EXAMPLE", "name": "Example Borough Council"},
        "parties": [
            {
                "id": "GB-PPON-EXAMPLE",
                "name": "Example Borough Council",
                "roles": ["buyer"],
                "address": {"locality": "Exampleton", "countryName": "United Kingdom"},
            }
        ],
        "tender": {
            "id": "REF-1",
            "title": "Playground repairs",
            "status": "active",
            "value": value,
            **({"tenderPeriod": {"endDate": deadline}} if deadline else {}),
            "documents": [
                {
                    "id": number,
                    "noticeType": "UK4",
                    "description": "Tender notice on Find a Tender",
                }
            ],
        },
    }


BOTH = {"amount": 100_000, "amountGross": 120_000, "currency": "GBP"}
OLD = _notice("000201-2026", "2026-11-02T10:00:00Z", "2026-12-01T12:00:00Z", BOTH)
NEW = _notice("000202-2026", "2026-11-20T10:00:00Z", "2027-01-15T12:00:00Z", BOTH)


def _tenders(family: Handler | list[Json], first: Json = OLD) -> Handler:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(OCID):
            if callable(family):
                return family(request)
            return httpx.Response(200, json={"releases": family})
        return httpx.Response(200, json={"releases": [first]})

    return site


@failures
@pytest.mark.asyncio
async def test_x5_a_notice_survives_when_its_later_versions_cannot_be_read(
    settings: Settings, failure: str
) -> None:
    down = {"now": True}

    def family(request: httpx.Request) -> httpx.Response:
        if down["now"]:
            return FAILURES[failure](request)
        return httpx.Response(200, json={"releases": [OLD, NEW]})

    desk = Desk(settings, UkTendersAdapter, _tenders(family))
    whole = await desk.execute("notices.get", notice="000201-2026")
    assert whole.data["notice"]["deadline"] == "2026-12-01T12:00:00Z"
    assert whole.partial is True
    # Whether a newer notice exists is unknown, which is not the same as no.
    assert "is_newest_notice" not in whole.data
    assert "is_newest_notice" not in whole.primitives[0].attributes
    assert "could not be read" in whole.data["notes"][0]

    short = await Desk(settings, UkTendersAdapter, _tenders(family)).records(
        "notices.get", notice="000201-2026"
    )
    assert [record.title for record in short.records] == ["Playground repairs"]
    assert short.incomplete is True

    # The hole was not kept, so the same call completes once the site is back.
    if failure != "429":  # The host still asks for a pause then.
        down["now"] = False
        later = await desk.execute("notices.get", notice="000201-2026")
        assert (later.partial, later.data["is_newest_notice"]) == (False, False)


@pytest.mark.asyncio
async def test_x5_an_empty_notice_family_does_not_make_a_notice_the_newest(
    settings: Settings,
) -> None:
    desk = Desk(settings, UkTendersAdapter, _tenders([]))
    answer = await desk.execute("notices.get", notice="000201-2026")
    assert answer.partial is True and "is_newest_notice" not in answer.data


@pytest.mark.asyncio
async def test_x5_a_notice_that_was_never_read_is_still_not_found(settings: Settings) -> None:
    desk = Desk(settings, UkTendersAdapter, lambda _: httpx.Response(404, json={}))
    with pytest.raises(ResourceNotFound):
        await desk.execute("notices.get", notice="000201-2026")


@pytest.mark.asyncio
async def test_x7_the_record_of_an_old_notice_names_the_newer_one(settings: Settings) -> None:
    desk = Desk(settings, UkTendersAdapter, _tenders([OLD, NEW]))
    answer = await desk.execute("notices.get", notice="000201-2026")
    facts = answer.primitives[0].attributes
    assert facts["deadline"] == "2026-12-01T12:00:00Z"
    assert facts["is_newest_notice"] is False
    assert facts["newest_notice"] == "000202-2026"
    assert facts["newest_deadline"] == "2027-01-15T12:00:00Z"
    assert answer.partial is False
    [record] = (await desk.records("notices.get", notice="000201-2026")).records
    [follow] = record.related
    assert (follow.capability, follow.options) == ("notices.get", {"notice": "000202-2026"})


@pytest.mark.asyncio
async def test_x7_the_record_of_the_newest_notice_says_so(settings: Settings) -> None:
    desk = Desk(settings, UkTendersAdapter, _tenders([OLD, NEW], first=NEW))
    facts = (await desk.execute("notices.get", notice="000202-2026")).primitives[0].attributes
    assert facts["is_newest_notice"] is True
    assert "newest_notice" not in facts and "newest_deadline" not in facts


@pytest.mark.asyncio
async def test_x7_a_newer_notice_without_a_deadline_lends_none(settings: Settings) -> None:
    won = _notice("000203-2026", "2026-12-05T10:00:00Z", None, BOTH)
    desk = Desk(settings, UkTendersAdapter, _tenders([OLD, NEW, won]))
    facts = (await desk.execute("notices.get", notice="000201-2026")).primitives[0].attributes
    assert facts["newest_notice"] == "000203-2026"
    assert "newest_deadline" not in facts


@failures
@pytest.mark.asyncio
async def test_x5_a_window_with_an_unread_day_is_partial(settings: Settings, failure: str) -> None:
    now = {"down": True}

    def site(request: httpx.Request) -> httpx.Response:
        if now["down"] and request.url.params["updatedFrom"].startswith("2026-11-19"):
            return FAILURES[failure](request)
        return httpx.Response(200, json={"releases": []})

    desk = Desk(settings, UkTendersAdapter, site)
    asked: Json = {"published_to": "2026-11-20", "days": 2}
    answer = await desk.execute("tenders.search", **asked)
    assert answer.data["window"]["complete"] is False and answer.partial is True
    if failure == "429":
        return
    now["down"] = False
    whole = await desk.execute("tenders.search", **asked)
    assert whole.data["window"]["complete"] is True and whole.partial is False


@pytest.mark.asyncio
async def test_x7_days_held_in_memory_keep_the_time_they_were_read(settings: Settings) -> None:
    desk = Desk(
        settings, UkTendersAdapter, lambda _: httpx.Response(200, json={"releases": []})
    )
    asked: Json = {"published_to": "2026-11-20", "days": 2}
    first = await desk.execute("tenders.search", **asked)
    pages = len(desk.asked)
    second = await desk.execute("awards.search", **asked)
    assert first.provenance.oldest_read_at is None
    assert len(desk.asked) == pages
    assert second.provenance.oldest_read_at is not None
    assert second.provenance.fetched_at == second.provenance.oldest_read_at


@pytest.mark.parametrize(
    ("published", "value", "with_vat"),
    [
        ({"amountGross": 120_000, "currency": "GBP"}, 120_000, True),
        (BOTH, 100_000, False),
        ({"amount": 100_000, "currency": "GBP"}, 100_000, None),
        ({}, None, None),
    ],
)
@pytest.mark.asyncio
async def test_a_value_says_whether_it_includes_vat(
    settings: Settings, published: Json, value: int | None, with_vat: bool | None
) -> None:
    notice = _notice("000201-2026", "2026-11-02T10:00:00Z", "2026-12-01T12:00:00Z", published)
    desk = Desk(settings, UkTendersAdapter, _tenders([notice], first=notice))
    answer = await desk.execute("notices.get", notice="000201-2026")
    for row in (answer.data["notice"], answer.primitives[0].attributes):
        assert (row.get("value"), row.get("value_is_with_vat")) == (value, with_vat)


# --------------------------------------------------------------------------------- GLEIF

BRANCH = "5493EXAMPLEBRANCH001"
HEAD = "5493EXAMPLEHEADOF001"
RECORDS = "/api/v1/lei-records"
COPY = "2026-12-01T08:00:00Z"


def _entity(lei: str, category: str, status: str, links: Json) -> Json:
    return {
        "type": "lei-records",
        "id": lei,
        "attributes": {
            "lei": lei,
            "entity": {
                "legalName": {"name": "SAMPLE TRADING LIMITED", "language": "en"},
                "legalAddress": {"addressLines": ["1 Sample Street"], "country": "AU"},
                "jurisdiction": "NZ",
                "category": category,
                "status": "ACTIVE",
            },
            "registration": {
                "initialRegistrationDate": "2023-03-01T00:00:00Z",
                "lastUpdateDate": "2024-05-06T07:08:09Z",
                "status": status,
            },
        },
        "relationships": {"managing-lou": {"links": {"related": "https://x.example"}}, **links},
    }


HEAD_LINK = {"head-office": {"links": {"relationship-record": "https://x.example"}}}
BRANCH_RECORD = _entity(BRANCH, "BRANCH", "LAPSED", HEAD_LINK)
HEAD_RECORD = _entity(HEAD, "GENERAL", "ISSUED", {})


def _head_office(kind: str = "IS_INTERNATIONAL_BRANCH_OF") -> Json:
    return {
        "data": {
            "type": "relationship-records",
            "attributes": {
                "validFrom": "2024-01-02T00:00:00Z",
                "relationship": {
                    "startNode": {"id": BRANCH, "type": "LEI"},
                    "endNode": {"id": HEAD, "type": "LEI"},
                    "type": kind,
                    "status": "ACTIVE",
                    "periods": [],
                },
                "registration": {"status": "PUBLISHED"},
            },
        }
    }


def _gleif(relationship: Handler | None = None) -> Handler:
    def site(request: httpx.Request) -> httpx.Response:
        meta: Json = {"goldenCopy": {"publishDate": COPY}}
        path = request.url.path
        if path == RECORDS:
            meta["pagination"] = {"total": 2, "currentPage": 1, "lastPage": 1}
            return httpx.Response(200, json={"meta": meta, "data": [BRANCH_RECORD, HEAD_RECORD]})
        if path == f"{RECORDS}/{BRANCH}":
            return httpx.Response(200, json={"meta": meta, "data": BRANCH_RECORD})
        if path == f"{RECORDS}/{HEAD}":
            return httpx.Response(200, json={"meta": meta, "data": HEAD_RECORD})
        if path == f"{RECORDS}/{BRANCH}/head-office-relationship":
            return relationship(request) if relationship else httpx.Response(
                200, json=_head_office()
            )
        raise AssertionError(path)

    return site


@pytest.mark.asyncio
async def test_x2_a_branch_and_its_head_office_look_different(settings: Settings) -> None:
    desk = Desk(settings, GLEIFAdapter, _gleif())
    answer = await desk.execute(
        "lei-records.search", field="entity.legalName", query="Sample Trading Limited"
    )
    assert answer.data["golden_copy_published_at"] == COPY
    branch, head = answer.primitives
    keys = ("entity_category", "entity_status", "registration_status", "last_updated")
    assert [branch.attributes[key] for key in keys] == [
        "BRANCH", "ACTIVE", "LAPSED", "2024-05-06T07:08:09Z",
    ]
    assert [head.attributes[key] for key in keys[:3]] == ["GENERAL", "ACTIVE", "ISSUED"]
    assert branch.attributes["has_head_office_record"] is True
    assert "has_head_office_record" not in head.attributes
    assert branch.updated_at is not None and branch.updated_at.isoformat().startswith("2024-05-06")
    # The short record of the branch leads to its head office.
    asked = {"field": "entity.legalName", "query": "Sample Trading Limited"}
    first, second = (await desk.records("lei-records.search", **asked)).records
    [follow] = [one for one in first.related if one.capability == "lei-records.parents"]
    assert follow.options == {"lei": BRANCH}
    assert not [one for one in second.related if one.capability == "lei-records.parents"]
    # The published record stays as it was for callers that read it.
    assert branch.attributes["attributes"] == BRANCH_RECORD["attributes"]


@pytest.mark.asyncio
async def test_x7_one_legal_entity_shows_the_date_of_the_file_and_of_its_record(
    settings: Settings,
) -> None:
    desk = Desk(settings, GLEIFAdapter, _gleif())
    answer = await desk.execute("lei-records.get", lei=BRANCH)
    assert answer.data["golden_copy_published_at"] == COPY
    short = await desk.records("lei-records.get", lei=BRANCH)
    assert short.records[0].facts["updated_at"].startswith("2024-05-06")


@pytest.mark.asyncio
async def test_x2_the_parents_of_a_branch_name_its_head_office(settings: Settings) -> None:
    desk = Desk(settings, GLEIFAdapter, _gleif())
    answer = await desk.execute("lei-records.parents", lei=BRANCH)
    data = answer.data
    assert data["child"]["entity_category"] == "BRANCH"
    assert data["child"]["last_updated"] == "2024-05-06T07:08:09Z"
    office = data["head_office"]
    assert office["status"] == "head_office_reported"
    assert office["head_office"]["lei"] == HEAD
    assert office["head_office"]["legal_name"] == "SAMPLE TRADING LIMITED"
    assert office["relationship"]["type"] == "IS_INTERNATIONAL_BRANCH_OF"
    # A head office is no accounting parent.
    assert data["direct_parent"]["status"] == data["ultimate_parent"]["status"] == "not_published"
    assert data["complete"] is True and answer.partial is False
    assert "branch" in data["scope"]
    child, head = [item for item in answer.primitives if item.kind == "organization"]
    assert child.attributes["head_office_lei"] == HEAD
    assert (head.identifiers["lei"], head.attributes["role"]) == (HEAD, "head_office")


@failures
@pytest.mark.asyncio
async def test_x5_a_head_office_that_cannot_be_read_is_no_missing_head_office(
    settings: Settings, failure: str
) -> None:
    desk = Desk(settings, GLEIFAdapter, _gleif(FAILURES[failure]))
    answer = await desk.execute("lei-records.parents", lei=BRANCH)
    assert answer.data["child"]["entity_category"] == "BRANCH"
    assert answer.data["head_office"]["status"] == "lookup_failed"
    assert answer.data["head_office"]["failure"]["message"]
    assert answer.data["complete"] is False and answer.partial is True


@pytest.mark.asyncio
async def test_x2_another_relationship_is_not_taken_for_a_head_office(settings: Settings) -> None:
    other = httpx.Response(200, json=_head_office("IS_FUND-MANAGED_BY"))
    desk = Desk(settings, GLEIFAdapter, _gleif(lambda _: other))
    answer = await desk.execute("lei-records.parents", lei=BRANCH)
    assert answer.data["head_office"]["status"] == "lookup_failed"


@pytest.mark.asyncio
async def test_x2_an_entity_that_is_no_branch_has_no_head_office_block(settings: Settings) -> None:
    desk = Desk(settings, GLEIFAdapter, _gleif())
    answer = await desk.execute("lei-records.parents", lei=HEAD)
    assert answer.data["head_office"] is None
    assert len(desk.asked) == 1


# ---------------------------------------------------------------------------------- FDIC

BANK = {
    "CERT": 7,
    "NAME": "Sample State Bank",
    "CITY": "Exampleville",
    "STALP": "KS",
    "STNAME": "Kansas",
    "ACTIVE": 1,
    "ASSET": 100,
    "REPDTE": "09/30/2026",
}


def _fdic(staff: Handler) -> Handler:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/financials"):
            return staff(request)
        return httpx.Response(200, json={"meta": {"total": 1}, "data": [{"data": BANK}]})

    return site


def _staff(_: httpx.Request) -> httpx.Response:
    row = {"CERT": 7, "REPDTE": "20260930", "NUMEMP": 51}
    return httpx.Response(200, json={"meta": {"total": 1}, "data": [{"data": row}]})


@pytest.mark.parametrize(
    ("capability", "options"),
    [("institutions.search", {"name": "Sample State Bank"}), ("institutions.get", {"cert": 7})],
)
@failures
@pytest.mark.asyncio
async def test_x5_a_bank_without_its_staff_is_never_kept(
    settings: Settings, capability: str, options: Json, failure: str
) -> None:
    now: dict[str, Handler] = {"staff": FAILURES[failure]}
    desk = Desk(settings, FDICAdapter, _fdic(lambda request: now["staff"](request)))

    def bank(answer: ExecuteResponse) -> Json:
        return answer.data.get("institution") or answer.data["institutions"][0]

    first = await desk.execute(capability, **options)
    assert (bank(first)["name"], bank(first)["employees"]) == ("Sample State Bank", None)
    assert first.partial is True
    if failure == "429":  # The host still asks for a pause, so a new read would be refused.
        return
    now["staff"] = _staff
    second = await desk.execute(capability, **options)
    assert (bank(second)["employees"], second.partial) == (51, False)
    asked = len(desk.asked)
    await desk.execute(capability, **options)
    assert len(desk.asked) == asked  # A whole answer is kept.


@pytest.mark.asyncio
async def test_x2_a_bank_record_carries_its_name_match_and_staff(settings: Settings) -> None:
    desk = Desk(settings, FDICAdapter, _fdic(_staff))
    answer = await desk.execute("institutions.search", name="Sample State Bank")
    facts = answer.primitives[0].attributes
    assert facts["name_match"] == answer.data["institutions"][0]["name_match"]
    assert (facts["employees"], facts["employees_as_of"]) == (51, "2026-09-30")
    one = (await desk.execute("institutions.get", cert=7)).primitives[0].attributes
    assert one["employees"] == 51 and "name_match" not in one


@pytest.mark.asyncio
async def test_x2_an_office_keeps_its_own_name_number_and_dates(settings: Settings) -> None:
    office = {
        "CERT": "7",
        "ID": "900001",
        "NAME": "Sample State Bank",
        "ADDRESS": "2 Example Road",
        "CITY": "Exampleville",
        "STALP": "KS",
        "ZIP": "00000",
        "MAINOFF": 0,
        "OFFNAME": "EAST SIDE BRANCH",
        "OFFNUM": 4,
        "SERVTYPE_DESC": "FULL SERVICE - BRICK AND MORTAR",
        "ESTYMD": "02/03/1901",
        "ACQDATE": "04/05/2002",
        "RUNDATE": "12/04/2026",
    }
    older = {"CERT": "7", "ID": "900002", "NAME": "Sample State Bank", "ACQDATE": None}

    def site(request: httpx.Request) -> httpx.Response:
        fields = set(request.url.params["fields"].split(","))
        rows = [{key: row[key] for key in row if key in fields | {"ID"}} for row in (office, older)]
        body = {"meta": {"total": 2}, "data": [{"data": row} for row in rows]}
        return httpx.Response(200, json=body)

    desk = Desk(settings, FDICAdapter, site)
    answer = await desk.execute("locations.search", cert=7)
    told = {
        "office_name": "EAST SIDE BRANCH",
        "office_number": 4,
        "service_type": "FULL SERVICE - BRICK AND MORTAR",
        "office_established": "1901-02-03",
        "office_acquired": "2002-04-05",
        "as_of": "2026-12-04",
    }
    row, bare = answer.data["locations"]
    assert row["name"] == "Sample State Bank"  # The bank, as before.
    assert {key: row[key] for key in told} == told
    assert {key: answer.primitives[0].attributes[key] for key in told} == told
    assert not any(bare[key] for key in told)
    assert not answer.primitives[1].attributes


# --------------------------------------------------------------------------- USAspending

AWARD_ID = "CONT_AWD_EXAMPLE1_0000_-NONE-_-NONE-"
AWARD = {
    "generated_unique_award_id": AWARD_ID,
    "piid": "EXAMPLE1",
    "total_obligation": 1500.0,
    "recipient": {"recipient_name": "SAMPLE PAVING LLC"},
    "period_of_performance": {
        "start_date": "2025-01-02",
        "end_date": "2026-12-31",
        "last_modified_date": "2026-06-07",
    },
}
CHANGES = [
    {
        "id": "CONT_TX_2",
        "action_date": "2026-06-07",
        "action_type": "F",
        "action_type_description": "TERMINATE FOR CONVENIENCE (COMPLETE OR PARTIAL)",
        "modification_number": "P00001",
        "description": "ENDED EARLY",
        "federal_action_obligation": -98_500.0,
    },
    {
        "id": "CONT_TX_1",
        "action_date": "2025-01-02",
        "action_type": None,
        "action_type_description": None,
        "modification_number": "0",
        "description": "PAVE A ROAD",
        "federal_action_obligation": 100_000.0,
    },
]


def _spending(changes: Handler, bodies: list[Json] | None = None) -> Handler:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/transactions/":
            if bodies is not None:
                bodies.append(json.loads(request.content))
            return changes(request)
        return httpx.Response(200, json=AWARD)

    return site


def _changes(more: bool = False) -> Handler:
    body = {"page_metadata": {"page": 1, "hasNext": more}, "results": CHANGES}
    return lambda _: httpx.Response(200, json=body)


@pytest.mark.asyncio
async def test_x7_an_award_says_when_it_changed_and_what_it_leaves_out(settings: Settings) -> None:
    desk = Desk(settings, USAspendingAdapter, _spending(_changes()))
    answer = await desk.execute("awards.get", award_id=AWARD_ID)
    assert answer.data["award"] == AWARD
    assert answer.primitives[0].attributes["last_modified_date"] == "2026-06-07"
    assert "modifications" not in answer.data
    assert len(desk.asked) == 1
    short = await desk.records("awards.get", award_id=AWARD_ID)
    assert "include_modifications" in str(short.limitations)


@pytest.mark.asyncio
async def test_x7_the_published_modifications_of_an_award_show_its_early_end(
    settings: Settings,
) -> None:
    bodies: list[Json] = []
    desk = Desk(settings, USAspendingAdapter, _spending(_changes(), bodies))
    answer = await desk.execute("awards.get", award_id=AWARD_ID, include_modifications=True)
    assert bodies == [
        {"award_id": AWARD_ID, "page": 1, "limit": 100, "sort": "action_date", "order": "desc"}
    ]
    told = {
        "number": "P00001",
        "date": "2026-06-07",
        "action": "TERMINATE FOR CONVENIENCE (COMPLETE OR PARTIAL)",
        "obligation_change_usd": -98_500.0,
        "description": "ENDED EARLY",
    }
    assert answer.data["modifications"][0] == told
    assert answer.data["modifications"][1]["action"] is None
    assert answer.primitives[0].attributes["modifications"] == answer.data["modifications"]
    assert answer.partial is False and "Older" not in answer.data["note"]

    desk = Desk(settings, USAspendingAdapter, _spending(_changes(more=True)))
    answer = await desk.execute("awards.get", award_id=AWARD_ID, include_modifications=True)
    assert "Older" in answer.data["note"]


@failures
@pytest.mark.asyncio
async def test_x5_an_award_survives_when_its_modifications_cannot_be_read(
    settings: Settings, failure: str
) -> None:
    desk = Desk(settings, USAspendingAdapter, _spending(FAILURES[failure]))
    answer = await desk.execute("awards.get", award_id=AWARD_ID, include_modifications=True)
    assert answer.data["award"]["total_obligation"] == 1500.0
    assert answer.data["modifications"] is None
    assert answer.partial is True and "could not be read" in answer.data["note"]


@failures
@pytest.mark.asyncio
async def test_x5_awards_survive_when_their_total_cannot_be_read(
    settings: Settings, failure: str
) -> None:
    def site(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("spending_by_award_count/"):
            return FAILURES[failure](request)
        row = {"Award ID": "EXAMPLE1", "Recipient Name": "SAMPLE PAVING LLC"}
        return httpx.Response(200, json={"results": [row], "page_metadata": {"hasNext": False}})

    desk = Desk(settings, USAspendingAdapter, site)
    answer = await desk.execute(
        "awards.search", recipient_search_text=["Sample Paving"], include_total=True
    )
    assert [row["Award ID"] for row in answer.data["awards"]] == ["EXAMPLE1"]
    assert answer.data["total"] is None
    assert answer.partial is True and "could not be read" in answer.data["note"]


# ----------------------------------------------------------------------------- Manifests


def _manifest(name: str) -> Callable[[HttpGateway], DeclarativeAdapter]:
    found = next(one for one in load_manifests() if one.id == name)
    return lambda http: DeclarativeAdapter(found, http)


BREWERY = {
    "id": "0000-example",
    "name": "Sample Brewing",
    "brewery_type": "micro",
    "address_1": "3 Example Way",
    "city": "Exampleville",
    "state_province": "Idaho",
    "postal_code": "00000",
    "country": "United States",
    "phone": "2085550100",
    "website_url": None,
}


@pytest.mark.parametrize("capability", ["breweries.search", "breweries.get"])
@pytest.mark.asyncio
async def test_x1_a_brewery_keeps_its_state_country_and_link(
    settings: Settings, capability: str
) -> None:
    search = capability.endswith("search")
    body = [BREWERY] if search else BREWERY
    options = {"query": "sample"} if search else {"id": BREWERY["id"]}
    desk = Desk(settings, _manifest("openbrewerydb"), lambda _: httpx.Response(200, json=body))
    answer = await desk.execute(capability, **options)
    record = answer.primitives[0]
    assert record.location == "Exampleville, Idaho, United States"
    assert record.url == "https://api.openbrewerydb.org/v1/breweries/0000-example"
    assert record.identifiers == {"openbrewerydb": "0000-example"}
    assert record.website is None  # The link to the record is no company website.
    assert record.attributes["phone"] == "2085550100"
    assert record.attributes["address"] == "3 Example Way, Exampleville, Idaho, 00000"


@pytest.mark.asyncio
async def test_x1_a_brewery_without_a_state_gets_no_stray_comma(settings: Settings) -> None:
    body = [{**BREWERY, "state_province": None}]
    desk = Desk(settings, _manifest("openbrewerydb"), lambda _: httpx.Response(200, json=body))
    answer = await desk.execute("breweries.search", query="sample")
    assert answer.primitives[0].location == "Exampleville, United States"


@pytest.mark.parametrize(
    ("provider", "capability", "options", "body", "url"),
    [
        (
            "osv",
            "vulnerabilities.get",
            {"id": "SAMPLE-1"},
            {"id": "SAMPLE-1", "summary": "A sample"},
            "https://api.osv.dev/v1/vulns/SAMPLE-1",
        ),
        (
            "pokeapi",
            "types.get",
            {"name": "sample"},
            {"id": 1, "name": "sample"},
            "https://pokeapi.co/api/v2/type/sample",
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_record_links_to_the_address_its_manifest_reads_it_from(
    settings: Settings, provider: str, capability: str, options: Json, body: Json, url: str
) -> None:
    desk = Desk(settings, _manifest(provider), lambda _: httpx.Response(200, json=body))
    answer = await desk.execute(capability, **options)
    assert answer.primitives[0].url == url == str(desk.asked[0].url)
