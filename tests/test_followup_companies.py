"""Company-register questions: a CNPJ beside other asks, same-name records, local-script names.

The cases use invented organizations so they test how a question is read and how a
same-name collision is resolved, not any one entity.
"""

from __future__ import annotations

from types import SimpleNamespace

import httpx
import pytest
from fastapi.testclient import TestClient

from pergamon import intent, registration
from pergamon.app import create_app
from pergamon.intents.organizations import OrganizationRoute, cnpj_route, collect, interpret
from pergamon.mappers_government import gleif_records
from pergamon.research import Record, RecordCall, _compact
from pergamon.run import Pick

# --------------------------------------------------------------------------- CNPJ routing


@pytest.mark.parametrize(
    ("question", "digits"),
    [
        (
            "Which Brazilian company is registered under CNPJ 00.000.000/0001-91, in which city "
            "and state is it based, and when did the registration begin?",
            "00000000000191",
        ),
        (
            "Who is the registered company behind Brazilian CNPJ 33.000.167/0001-01, where is "
            "it based, and what is its registration start date?",
            "33000167000101",
        ),
        (
            "Where is the company with CNPJ 00000000000191 located and when was it opened?",
            "00000000000191",
        ),
    ],
)
def test_a_cnpj_with_city_and_date_asks_is_read_as_a_registration_number(question, digits):
    routes = (intent.interpret(question), registration.interpret(question), cnpj_route(question))
    for route in routes:
        assert route is not None
        calls = [(c.provider, c.capability) for c in route.calls]
        assert calls == [("brasilapi", "companies.get")]
        assert route.calls[0].options == {"cnpj": digits}


def test_a_question_without_a_cnpj_is_not_taken_by_the_cnpj_helper():
    assert cnpj_route("Which city has the postal code 01310-100 in Brazil?") is None


# --------------------------------------------------------------------------- same-name records


def _lei(lei: str, title: str, legal: str, headquarters: str, jurisdiction: str = "NL") -> Record:
    return Record(
        id=f"gleif:{lei}",
        kind="organization",
        title=title,
        identifiers={"lei": lei},
        facts={"location": legal, "headquarters": headquarters, "jurisdiction": jurisdiction},
    )


class GleifRun:
    """Answer GLEIF calls by the field searched, so a name search and a full-text search differ."""

    def __init__(self, by_field: dict[str, list[Record]], detail: Record | None = None) -> None:
        self.by_field = by_field
        self.detail = detail
        self.request = SimpleNamespace(limit=None)
        self.notes: list[tuple[str, bool]] = []

    def note(self, message: str, *, incomplete: bool = False) -> None:
        self.notes.append((message, incomplete))

    async def read(self, item: RecordCall, size: int = 10, **_: object) -> list[Pick]:
        if item.capability == "lei-records.get":
            return [Pick(0, self.detail)] if self.detail else []
        return [Pick(0, r) for r in self.by_field.get(str(item.options["field"]), [])][:size]

    async def read_many(self, items: list[RecordCall], size: int, **_: object):
        return [await self.read(item, size) for item in items]


STREET = "Kade 4, Utrecht, NL, 3511AA"
HOME = _lei("A" * 19 + "1", "Harbourline Holding B.V.", STREET, STREET)
BRANCH = _lei(
    "A" * 19 + "2",
    "HARBOURLINE HOLDING B.V.",
    "Hafenweg 9, Rotterdam, NL, 3011AA",
    STREET,
)
NAMED_BRANCH = _lei(
    "A" * 19 + "3",
    "Harbourline Holding B.V. (Lisbon Branch)",
    "Rua Alta 1, Lisboa, PT, 1100",
    STREET,
)
QUESTION = (
    "Which LEI is registered for Harbourline Holding B.V., and on which street in Utrecht "
    "is its registered address?"
)


def test_the_places_a_question_names_are_kept_apart_from_the_name():
    route = interpret(QUESTION)
    assert isinstance(route, OrganizationRoute)
    assert route.subject == "Harbourline Holding B.V."
    assert route.places == ["utrecht"]


async def test_the_place_the_question_names_chooses_among_same_name_records():
    run = GleifRun({"entity.legalName": [BRANCH, HOME, NAMED_BRANCH]}, detail=HOME)
    rows = await collect(run, interpret(QUESTION))
    assert [row.key for row in rows] == [HOME.id]
    assert rows[0].fields["identifiers"].value == {"lei": "A" * 19 + "1"}
    assert rows[0].fields["title"].confidence != "candidate"
    assert any("Utrecht" in message and not late for message, late in run.notes)
    assert not any(late for _, late in run.notes)


async def test_two_records_at_the_named_place_stay_candidates():
    twin = _lei("A" * 19 + "4", "Harbourline Holding B.V.", STREET, STREET)
    run = GleifRun({"entity.legalName": [HOME, twin, BRANCH]}, detail=HOME)
    rows = await collect(run, interpret(QUESTION))
    assert len(rows) == 3
    assert all(row.fields["title"].confidence == "candidate" for row in rows)


async def test_a_place_in_no_record_leaves_every_same_name_record_open():
    run = GleifRun({"entity.legalName": [BRANCH, NAMED_BRANCH]})
    rows = await collect(run, interpret(QUESTION))
    assert len(rows) == 2
    assert all(row.fields["title"].confidence == "candidate" for row in rows)


# --------------------------------------------------------------------------- local script


_ADDRESS = "港1丁目2番3号"
_NAME = "海風ホールディングス株式会社"
KANJI = _lei("B" * 19 + "1", _NAME, f"{_ADDRESS}, 東京都 港区, JP", _ADDRESS, "JP")
JP_QUESTION = (
    "Give me the LEI of Seaglass Holdings, Inc. in Japan, plus the Tokyo ward in its "
    "registered address."
)


@pytest.mark.parametrize(
    ("kind", "confirmed"),
    [("ALTERNATIVE_LANGUAGE_LEGAL_NAME", True), ("PREVIOUS_LEGAL_NAME", False)],
)
async def test_only_a_current_legal_translation_confirms_a_local_script_match(kind, confirmed):
    call = RecordCall(
        provider="gleif", capability="lei-records.search", options={"query": "Seaglass Holdings"}
    )
    name = "Seaglass Holdings, Inc."
    entity = {
        "legalName": {"name": _NAME},
        "jurisdiction": "JP",
        "legalAddress": {"city": "東京都 港区", "country": "JP"},
        "otherNames": [{"name": name, "type": kind, "language": "en"}],
    }
    lei = "B" * 19 + "1"
    data = {"records": [{"id": lei, "attributes": {"lei": lei, "entity": entity}}]}
    [item] = gleif_records(call.provider, call.capability, data, call.options)
    record = _compact(call, item)
    assert record.title == _NAME
    assert record.facts.get("alternative_legal_names") == ([name] if confirmed else None)
    run = GleifRun({"entity.legalName": [], "fulltext": [record]})
    [row] = await collect(run, interpret(JP_QUESTION))
    assert row.fields["identifiers"].value == {"lei": lei}
    assert (row.fields["title"].confidence != "candidate") is confirmed


async def test_one_local_script_record_in_the_named_country_is_a_labelled_candidate():
    run = GleifRun({"entity.legalName": [], "fulltext": [KANJI]})
    rows = await collect(run, interpret(JP_QUESTION))
    assert [row.key for row in rows] == [KANJI.id]
    assert rows[0].fields["identifiers"].value == {"lei": "B" * 19 + "1"}
    assert rows[0].fields["title"].confidence == "candidate"
    assert any("another script" in message and late for message, late in run.notes)


@pytest.mark.parametrize(
    "hits",
    [
        [KANJI, _lei("B" * 19 + "2", "海風商事株式会社", "港1丁目", "港1丁目", "JP")],
        [_lei("B" * 19 + "3", _NAME, "서울", "서울", "KR")],
        [_lei("B" * 19 + "4", "Seaglass Trading Co., Ltd.", "Minato, Tokyo, JP", "Minato", "JP")],
    ],
    ids=["two local-script records", "another country", "a Latin name that differs"],
)
async def test_the_local_script_candidate_needs_exactly_one_record_in_the_named_country(hits):
    run = GleifRun({"entity.legalName": [], "fulltext": hits})
    assert await collect(run, interpret(JP_QUESTION)) == []


async def test_a_local_script_record_is_not_offered_when_the_question_names_no_country():
    run = GleifRun({"entity.legalName": [], "fulltext": [KANJI]})
    route = interpret("Give me the LEI of Seaglass Holdings, Inc. and its registered address.")
    assert isinstance(route, OrganizationRoute) and route.region is None
    assert await collect(run, route) == []


# --------------------------------------------------------------------------- charity fallback


def test_the_open_register_answers_a_charity_when_the_directory_times_out(settings):
    settings.enable_ask = True

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.host != "opencharities.uk":
            raise httpx.ReadTimeout("slow", request=request)
        if request.url.path == "/search.json":
            hit = {
                "name": "The Lantern Trust",
                "charity_number": "777771",
                "status": "active",
                "country": "ew",
                "id": "ew/777771",
            }
            return httpx.Response(
                200,
                json={
                    "query": request.url.params["q"],
                    "filters": {"country": "ew"},
                    "page": 1,
                    "count": 1,
                    "count_capped": False,
                    "next": None,
                    "results": [hit],
                },
            )
        return httpx.Response(
            200,
            json={
                "name": "THE LANTERN TRUST",
                "charity_number": "777771",
                "status": "Registered",
                "country_code": "EW",
                "date_registered": "1999-05-04",
                "legal_form": "Charitable company",
                "company_number": "01234567",
            },
        )

    with TestClient(
        create_app(settings, http_transport=httpx.MockTransport(respond), resolve_dns=False)
    ) as client:
        report = client.post(
            "/v1/ask",
            json={
                "question": "What charity number and company number are listed for The Lantern "
                "Trust, and when was it registered as a charity?"
            },
        ).json()
    (row,) = report["rows"]
    assert row["fields"]["identifiers"]["value"]["company_number"] == "01234567"
    assert row["fields"]["identifiers"]["value"]["charity_number"] == "777771"
    assert row["fields"]["registration_date"]["value"] == "1999-05-04"
