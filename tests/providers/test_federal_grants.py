from __future__ import annotations

import json
from datetime import date, datetime, timedelta
from fnmatch import fnmatchcase
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import federal_grants
from pergamon.providers.federal_grants import build_adapters

SEARCH = "opportunities.search"
GET = "opportunities.get"
TODAY = date(2027, 1, 10)


def _hit(key: int, title: str, **changes: Any) -> dict[str, Any]:
    return {
        "id": str(key),
        "number": f"EX-{key}",
        "title": title,
        "agencyCode": "DOT-FTA",
        "agency": "DOT - Federal Transit Administration",
        "openDate": "12/01/2026",
        "closeDate": "02/09/2027",
        "oppStatus": "posted",
        "docType": "synopsis",
        "cfdaList": ["20.526"],
    } | changes


def _record(number: int, title: str = "Example", **notice: Any) -> dict[str, Any]:
    return {
        "id": number,
        "opportunityNumber": f"EX-{number}",
        "opportunityTitle": title,
        "owningAgencyCode": "DOT-FTA",
        "publisherUid": "staff-login",
        "opportunityCategory": {"category": "D", "description": "Discretionary"},
        "docType": "synopsis",
        "ost": "POSTED",
        "originalDueDate": "Jan 20, 2027 12:00:00 AM EST",
        "synopsis": {
            "agencyContactName": "Pat  Example\nGrantor",
            "agencyContactPhone": "202-555-0100",
            "agencyContactEmail": "grants@example.org",
            "agencyContactDesc": "Grants desk &amp; help",
            "agencyDetails": {"agencyName": "DOT - Federal Transit Administration"},
            "topAgencyDetails": {"agencyName": "Department of Transportation"},
            "synopsisDesc": "<p>Buys clean <b>buses</b>.</p><p>See <a href='https://example.org/x'>"
            "the page</a> &ndash; now.</p>",
            "responseDate": "Feb 09, 2027 12:00:00 AM EST",
            "postingDate": "Dec 01, 2026 12:00:00 AM EST",
            "archiveDate": "Mar 11, 2027 12:00:00 AM EST",
            "lastUpdatedDate": "Dec 02, 2026 09:00:00 AM EST",
            "costSharing": True,
            "numberOfAwards": "12",
            "estimatedFunding": "5000000",
            "awardCeiling": "750000",
            "awardFloor": "none",
            "applicantEligibilityDesc": "Transit agencies.",
            "applicantTypes": [
                {"id": "02", "description": "City or township governments"},
                {"id": "25", "description": 'Others (see text field entitled "More")'},
            ],
            "fundingInstruments": [{"id": "G", "description": "Grant"}],
            "fundingActivityCategories": [
                {"id": "O", "description": 'Other (see text field entitled "X" for clarification)'}
            ],
            "fundingDescLinkUrl": "https://",
            **notice,
        },
        "cfdas": [{"cfdaNumber": "20.526", "programTitle": "Buses"}, {"id": 5}],
        "synopsisAttachmentFolders": [],
        "synopsisDocumentURLs": [],
        "synAttChangeComments": [],
        "opportunityPkgs": [],
        "closedOpportunityPkgs": [],
        "relatedOpps": [],
        "opportunityHistoryDetails": [],
    }


AGENCIES = [
    {
        "label": "Department of Transportation",
        "value": "DOT",
        "subAgencyOptions": [
            {"label": "Department of Transportation", "value": "DOT"},
            {"label": "DOT - Federal Transit Administration", "value": "DOT-FTA"},
            {"label": "DOT Federal Aviation Administration ", "value": "DOT-FAA"},
            {"label": "Airport Improvement", "value": "DOT-FAA-AIP"},
            {"label": "FAA - Aviation Next Gen", "value": "DOT-FAA-ANG"},
            {"label": "Under Secretary for Policy", "value": "DOT-DOT X-50"},
        ],
    },
    {
        "label": "Department of the Treasury",
        "value": "USDOT",
        "subAgencyOptions": [{"label": "Internal Revenue Service", "value": "USDOT-IRS"}],
    },
    {"label": "Environmental Protection Agency", "value": "EPA", "subAgencyOptions": []},
    {
        "label": "Department of Homeland Security",
        "value": "DHS",
        "subAgencyOptions": [
            {"label": "Department of Homeland Security - FEMA", "value": "DHS-DHS"},
            {"label": "Region 1", "value": "DHS-DHS-R1"},
            {"label": "United States Coast Guard ", "value": "DHS-USCG"},
        ],
    },
    {
        "label": "Department of Health and Human Services",
        "value": "HHS",
        "subAgencyOptions": [{"label": "National Institutes of Health", "value": "HHS-NIH11"}],
    },
    {
        "label": "Department of Commerce",
        "value": "DOC",
        "subAgencyOptions": [
            {"label": "National Oceanic and Atmospheric Administration", "value": "DOC-NOAA"},
            {"label": "DOC NOAA - ERA Production", "value": "DOC-DOCNOAAERA"},
        ],
    },
    {
        "label": "Department of Defense",
        "value": "DOD",
        "subAgencyOptions": [
            {"label": "Office of Naval Research", "value": "DOD-ONR"},
            {"label": "NAVAIR", "value": "DOD-ONR-AIR"},
        ],
    },
    {
        "label": "Department of Energy",
        "value": "DOE",
        "subAgencyOptions": [{"label": "Golden Field Office", "value": "DOE-GFO"}],
    },
    {
        "label": "Department of Energy - Office of Science",
        "value": "PAMS",
        "subAgencyOptions": [{"label": "Office of Science", "value": "PAMS-SC"}],
    },
    {
        "label": "Department of State",
        "value": "DOS",
        "subAgencyOptions": [
            {"label": f"U.S. Mission to Example {number}", "value": f"DOS-X{number}"}
            for number in range(219)
        ],
    },
]


def _codes() -> list[str]:
    tops = [top["value"] for top in AGENCIES]
    subs = [sub["value"] for top in AGENCIES for sub in top["subAgencyOptions"]]
    return list(dict.fromkeys(tops + subs))


def _newest(day: str) -> str:
    """Sorts dates as the publisher does, with empty ones last in both orders."""
    return datetime.strptime(day, "%m/%d/%Y").date().isoformat() if day else ""


class Publisher:
    """Answers like Grants.gov. ``by_keyword`` holds the rows for one exact keyword text."""

    def __init__(self) -> None:
        self.hits: list[dict[str, Any]] = []
        self.by_keyword: dict[str, list[dict[str, Any]]] = {}
        self.by_eligibility: dict[str, list[dict[str, Any]]] = {}
        self.records: dict[int, dict[str, Any]] = {}
        self.counts: dict[str, int] | None = None
        self.hit_count: int | None = None
        self.broken: set[int] = set()
        self.searches: list[dict[str, Any]] = []
        self.probes: list[dict[str, Any]] = []
        self.opened: list[int] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST" and request.url.host == "api.grants.gov"
        body = json.loads(request.content)
        if request.url.path == "/v1/api/fetchOpportunity":
            return self._open(body["opportunityId"])
        assert request.url.path == "/v1/api/search2"
        (self.searches if body["rows"] in (100, federal_grants._MAX_ROWS) else self.probes).append(
            body
        )
        hits = self.hits
        if codes := body.get("agencies"):
            wanted = codes.split("|")
            if len(wanted) > 190:
                # The live service gives no error here, and leaves out the counts.
                return self._reply({"oppHits": [], "hitCount": 0, "oppStatusOptions": []})
            # It ignores a code with a plain space.
            hits = [
                hit
                for hit in hits
                if any(" " not in one and fnmatchcase(hit["agencyCode"], one) for one in wanted)
            ]
        if body.get("oppNum"):
            hits = [hit for hit in hits if hit["number"] == body["oppNum"]]
        elif keyword := body.get("keyword"):
            hits = self.by_keyword.get(keyword, [])
        both = f"{body.get('keyword', '')} {body.get('eligibilities', '')}"
        hits = self.by_eligibility.get(both, hits)
        statuses = body["oppStatuses"].split("|")
        counts = self.counts or {
            status: sum(hit["oppStatus"] == status for hit in hits)
            for status in ("posted", "forecasted", "closed", "archived")
        }
        shown = [hit for hit in hits if hit["oppStatus"] in statuses]
        if body.get("sortBy"):
            field, _ = body["sortBy"].split("|")
            shown = sorted(shown, key=lambda hit: _newest(hit[field]), reverse=True)
        start = body.get("startRecordNum", 0)
        return self._reply(
            {
                "agencies": AGENCIES,
                "oppHits": shown[start : start + body["rows"]],
                "hitCount": len(shown) if self.hit_count is None else self.hit_count,
                "oppStatusOptions": [{"value": k, "count": v} for k, v in counts.items()],
                "errorMsgs": [],
            }
        )

    def _open(self, number: int) -> httpx.Response:
        self.opened.append(number)
        if number in self.broken:
            return self._reply({"message": "No response received"})
        empty = {"revision": 0, "opportunityPkgs": []}
        return self._reply(self.records.get(number, empty))

    @staticmethod
    def _reply(data: dict[str, Any]) -> httpx.Response:
        return httpx.Response(200, json={"errorcode": 0, "msg": "ok", "data": data})


@pytest.fixture
def publisher(monkeypatch: pytest.MonkeyPatch) -> Publisher:
    monkeypatch.setattr(federal_grants, "_today", lambda: TODAY)
    return Publisher()


@pytest.fixture
def adapter(publisher: Publisher, settings: Settings, json_transport: Any) -> Any:
    http = HttpGateway(settings, transport=json_transport(publisher), resolve_dns=False)
    return build_adapters(settings, http)[0]


def _ids(result: Any) -> list[str]:
    return [row["opportunity_id"] for row in result.data["opportunities"]]


def _numbered(*numbers: int, **changes: Any) -> list[dict[str, Any]]:
    return [_hit(number, f"Grant {number}", **changes) for number in numbers]


async def test_search_row_has_the_hit_and_the_details(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(bus OR buses)"] = [_hit(1, "Transit &ndash; Vehicles")]
    publisher.records[1] = _record(1)
    result = await call_adapter(adapter, SEARCH, {"query": "Which grants fund buses?"})
    row = result.data["opportunities"][0]
    assert row["title"] == "Transit – Vehicles"
    assert row["status"] == "open"
    assert (row["posted"], row["deadline"]) == ("2026-12-01", "2027-02-09")
    assert row["url"] == "https://www.grants.gov/search-results-detail/1"
    assert row["department"] == "Department of Transportation"
    assert row["total_funding"] == 5_000_000
    assert row["award_ceiling"] == 750_000
    assert row["award_floor"] is None
    assert row["expected_awards"] == 12
    assert row["cost_sharing_required"] is True
    assert row["categories"] == ["Other"]
    assert row["who_can_apply"] == [
        "City or township governments",
        "Others, explained in eligibility_text",
    ]
    assert row["contact"] == {
        "name": "Pat Example",
        "title": "Grantor",
        "phone": "202-555-0100",
        "email": "grants@example.org",
        "more": "Grants desk & help",
        "label": "This is the agency's published contact. The name may be one employee's.",
    }
    assert row["announcement_url"] is None
    assert row["matched_on"] == "all_words"
    assert row["words_found_in"] == "description"
    assert row["mention"].startswith("Buys clean buses.")
    assert "forecast_warning" not in row
    assert result.data["total"] == 1
    assert result.data["next_offset"] is None
    assert result.data["matches_by_status"]["open"] == 1
    assert result.source_urls == [
        "https://api.grants.gov/v1/api/search2",
        "https://api.grants.gov/v1/api/fetchOpportunity",
    ]
    item = result.primitives[0]
    assert item.document_type == "federal grant opportunity"
    assert item.identifiers == {"opportunity_id": "1", "opportunity_number": "EX-1"}
    assert item.published_at.date() == date(2026, 12, 1)


async def test_search_sends_the_publisher_codes(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1)
    options = {
        "status": ["closed", "archived"],
        "who_can_apply": ["tribe"],
        "category": ["law_and_justice", "environment"],
        "funding_type": ["cooperative_agreement"],
        "assistance_listing": "93.8rp",
        "details": False,
    }
    await call_adapter(adapter, SEARCH, options)
    sent = publisher.searches[0]
    assert sent["oppStatuses"] == "closed|archived"
    assert sent["eligibilities"] == "07|11|99|25"
    assert sent["fundingCategories"] == "LJL|ENV"
    assert sent["fundingInstruments"] == "CA"
    assert sent["cfda"] == "93.8RP"
    assert sent["rows"] == 10_000
    assert "keyword" not in sent


async def test_default_status_is_open_and_forecast(adapter: Any, publisher: Publisher) -> None:
    await call_adapter(adapter, SEARCH, {})
    assert publisher.searches[0]["oppStatuses"] == "posted|forecasted"


@pytest.mark.parametrize(
    ("query", "keyword"),
    [
        ("cyber-security", '(cybersecurity OR "cyber security")'),
        ("Cyber Security grants", '(cybersecurity OR "cyber security")'),
        (
            "what grants pay for police équipment?",
            "((police) AND (equipment)) OR ((policeequipment))",
        ),
        ("EX-26-01", '("ex-26-01" OR "ex 26 01")'),
        ("water AND pipes", "((water) AND (pipes)) OR ((waterpipes))"),
        ("How much money is there to buy pipes when due?", "(pipes)"),
        ("x-ray", '("x-ray" OR "x ray")'),
        ("boxes", "(box OR boxes)"),
        ("body-worn", "((body) AND (worn)) OR ((bodyworn))"),
        ("body worn", "((body) AND (worn)) OR ((bodyworn))"),
    ],
)
async def test_words_become_a_keyword(
    adapter: Any, publisher: Publisher, query: str, keyword: str
) -> None:
    publisher.by_keyword[keyword] = _numbered(4)
    result = await call_adapter(adapter, SEARCH, {"query": query, "details": False})
    assert _ids(result) == ["4"]


async def test_best_match_order(adapter: Any, publisher: Publisher) -> None:
    old = {"oppStatus": "forecasted", "openDate": "05/20/2021", "closeDate": ""}
    publisher.by_keyword["((school) AND (bus OR buses)) OR ((schoolbus))"] = [
        _hit(1, "School bus money", **old),
        *_numbered(2, 3),
        _hit(4, "Buses for a School"),
        _hit(5, "Schools for business"),
    ]
    publisher.by_keyword['("school bus" OR "school buses")'] = _numbered(3)
    options = {"query": "school buses", "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    assert _ids(result) == ["4", "3", "2", "5", "1"]
    how = [row["matched_on"] for row in result.data["opportunities"]]
    assert how == ["title", "exact_phrase", "all_words", "all_words", "title"]
    assert publisher.opened == []


async def test_misspelled_word_that_one_old_notice_has(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(polise)"] = _numbered(9, oppStatus="archived")
    publisher.by_keyword["polise~"] = [
        *(_hit(number, "Police cars") for number in range(1, 50)),
        _hit(50, "Polish language"),
    ]
    publisher.by_keyword["(police OR polise)"] = [_hit(1, "Police cars")]
    result = await call_adapter(adapter, SEARCH, {"query": "polise", "details": False})
    assert _ids(result) == ["1"]
    assert result.data["opportunities"][0]["matched_on"] == "title"
    assert "Hardly any notice has polise. The search also took police." in result.data["note"]
    assert "Words searched are police." in result.data["note"]


async def test_misspelled_word_that_no_title_has(adapter: Any, publisher: Publisher) -> None:
    near = _numbered(*range(1, 121))
    publisher.by_keyword |= {"ambulence~": near, "(ambulence~)": near[:2]}
    publisher.records = {1: _record(1), 2: _record(2)}
    result = await call_adapter(adapter, SEARCH, {"query": "ambulence"})
    row = result.data["opportunities"][0]
    assert row["matched_on"] == "similar_spelling"
    assert row["words_found_in"].startswith("not checked")
    assert "took ambulence in similar spellings." in result.data["note"]


async def test_rare_word_is_left_alone(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(sirens)"] = _numbered(1, 2)
    publisher.by_keyword["sirens~"] = [_hit(number, "Siren") for number in range(1, 9)]
    result = await call_adapter(adapter, SEARCH, {"query": "sirens", "details": False})
    assert _ids(result) == ["1", "2"]
    assert "Hardly any" not in result.data["note"]


async def test_nonsense_word_is_found_nowhere(adapter: Any, publisher: Publisher) -> None:
    near = _numbered(*range(1, 30), oppStatus="archived")
    publisher.by_keyword |= {"zzzzqq~": near, "(zzzzqq~)": near}
    result = await call_adapter(adapter, SEARCH, {"query": "zzzzqq", "details": False})
    assert result.data["note"].startswith("Nothing of any status fits.")
    assert result.data["matches_by_status"]["archived"] == 0


async def test_only_some_words(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(zorb) OR (pumps)"] = _numbered(1)
    publisher.records[1] = _record(1, synopsisDesc="Two pumps")
    result = await call_adapter(adapter, SEARCH, {"query": "zorb pumps"})
    row = result.data["opportunities"][0]
    assert row["matched_on"] == "some_words"
    assert row["words_found_in"] == "only some of the words were found"
    assert (row["words_in_text"], row["words_not_in_text"]) == (["pumps"], ["zorb"])
    assert result.data["note"].startswith("Nothing of any status has all the words")
    assert "Words searched are zorb, pumps." in result.data["note"]


async def test_query_without_search_words(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2)
    options = {"query": "what grants can help us", "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    assert result.data["total"] == 2
    assert "The query has no words to search for" in result.data["note"]


async def test_empty_answer_points_to_other_statuses(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(sirens)"] = _numbered(1, 2, oppStatus="closed")
    result = await call_adapter(adapter, SEARCH, {"query": "sirens"})
    assert result.data["opportunities"] == []
    assert "Nothing open or forecasted fits. The same search finds 2 closed" in result.data["note"]


async def test_empty_answer_of_any_status(adapter: Any, publisher: Publisher) -> None:
    result = await call_adapter(adapter, SEARCH, {"query": "zorb blip"})
    assert result.data["note"].startswith("Nothing of any status fits. Use fewer")
    assert result.page.total == 0


async def test_applicants_in_the_question(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(radios)"] = _numbered(1, 2, 3)
    publisher.by_eligibility["(radios) 05|99"] = _numbered(2)
    options = {"query": "radios for school districts", "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    marks = {r["opportunity_id"]: r["applicant_match"] for r in result.data["opportunities"]}
    assert marks == {"2": "listed", "1": "see_text", "3": "see_text"}
    assert _ids(result)[0] == "2"
    assert "read as who_can_apply school_district" in result.data["note"]
    assert "2 of 3 matches name no applicant type" in result.data["note"]


async def test_listed_only(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1)
    options = {"who_can_apply": ["city"], "listed_only": True, "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    assert [sent["eligibilities"] for sent in publisher.searches] == ["02|99"]
    assert result.data["opportunities"][0]["applicant_match"] == "listed"


FAA = ["DOT-FAA", "DOT-FAA-AIP", "DOT-FAA-ANG"]
DOT = ["DOT", "DOT-DOT X-50", *FAA, "DOT-FTA"]
ENERGY = ["DOE", "DOE-GFO", "PAMS", "PAMS-SC"]


@pytest.mark.parametrize(
    ("asked", "codes"),
    [
        ("Transportation", DOT),
        ("U.S. Department of Transportation", DOT),
        ("USDOT", DOT),
        ("transportaton", DOT),
        ("DOT", DOT),
        ("dot-dot x-50", ["DOT-DOT X-50"]),
        ("Treasury", ["USDOT", "USDOT-IRS"]),
        ("fta", ["DOT-FTA"]),
        ("dot-faa", FAA),
        ("FAA", FAA),
        ("Federal Aviation", FAA),
        ("FEMA", ["DHS-DHS", "DHS-DHS-R1"]),
        ("NIH", ["HHS-NIH11"]),
        ("NOAA", ["DOC-DOCNOAAERA", "DOC-NOAA"]),
        ("Navy", ["DOD-ONR", "DOD-ONR-AIR"]),
        ("DOE", ENERGY),
        ("Energy", ENERGY),
        ("DOT Airport Improvement", ["DOT-FAA-AIP"]),
        ("epa", ["EPA"]),
    ],
)
async def test_agency_names(
    adapter: Any, publisher: Publisher, asked: str, codes: list[str]
) -> None:
    publisher.hits = [_hit(at, "Any", agencyCode=code) for at, code in enumerate(_codes(), 1)]
    options = {"agency": asked, "limit": 50, "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    found = [row["agency_code"] for row in result.data["opportunities"]]
    assert sorted(found) == codes
    assert "Agencies searched are" in result.data["note"]


@pytest.mark.parametrize("asked", ["State", "State Department", "DOS"])
async def test_large_department(adapter: Any, publisher: Publisher, asked: str) -> None:
    publisher.hits = [_hit(at, "Any", agencyCode=code) for at, code in enumerate(_codes(), 1)]
    result = await call_adapter(adapter, SEARCH, {"agency": asked, "details": False})
    assert result.data["total"] == 220
    assert len(publisher.searches[0]["agencies"]) < 50


async def test_search_that_is_too_long(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1)
    with pytest.raises(InvalidOptions, match="did not run a search this long"):
        await call_adapter(adapter, SEARCH, {"agency": "Mission to Example", "details": False})


async def test_unknown_agency(adapter: Any) -> None:
    with pytest.raises(InvalidOptions, match="no agency like Ministry of Sound"):
        await call_adapter(adapter, SEARCH, {"agency": "Ministry of Sound"})
    with pytest.raises(InvalidOptions, match="Did you mean National Institutes of Health") as error:
        await call_adapter(adapter, SEARCH, {"agency": "National Institutes of Helthiness"})
    assert "Department of State" in error.value.details["departments"]


async def test_deadline_window_and_order(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = [
        _hit(1, "Late", closeDate="03/01/2027"),
        _hit(2, "Today", closeDate="01/10/2027"),
        _hit(3, "Edge", closeDate="01/20/2027"),
        _hit(4, "Over", closeDate="01/21/2027"),
        _hit(5, "None", closeDate=""),
        _hit(6, "Past", closeDate="01/09/2027"),
        _hit(7, "Older", closeDate="01/02/2027"),
    ]
    options = {"closing_within_days": 10, "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    assert _ids(result) == ["2", "3"]
    assert result.data["total"] == 2
    assert "Rows with no published deadline are left out" in result.data["note"]
    assert "before the date filter" in result.data["note"]
    everything = await call_adapter(adapter, SEARCH, {"details": False})
    assert _ids(everything) == ["2", "3", "4", "1", "5", "6", "7"]
    dates = {"closes_from": "2027-01-21", "closes_to": "2027-03-01", "details": False}
    assert _ids(await call_adapter(adapter, SEARCH, dates)) == ["4", "1"]
    none = await call_adapter(adapter, SEARCH, {"closes_from": "2030-01-01"})
    assert none.data["note"].startswith("7 rows fit the other filters, but none has a date")


async def test_forecasts_in_a_deadline_window(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2, oppStatus="forecasted", closeDate="")
    result = await call_adapter(adapter, SEARCH, {"closing_within_days": 60, "details": False})
    assert _ids(result) == []
    assert "That includes 2 forecasts" in result.data["note"]
    assert "do not carry their expected deadline" in result.data["note"]


async def test_forecasts_come_newest_first(adapter: Any, publisher: Publisher) -> None:
    planned = {"oppStatus": "forecasted", "closeDate": ""}
    publisher.hits = [
        _hit(1, "Old", openDate="08/01/2024", **planned),
        _hit(2, "New", openDate="12/20/2026", **planned),
        _hit(3, "Middle", openDate="12/01/2025", **planned),
        _hit(4, "Open"),
    ]
    options = {"status": ["forecasted"], "details": False}
    assert _ids(await call_adapter(adapter, SEARCH, options)) == ["2", "3", "1"]
    both = {"sort": "closing_soon", "details": False}
    assert _ids(await call_adapter(adapter, SEARCH, both)) == ["4", "2", "3", "1"]


async def test_deadline_window_deep_in_a_long_list(
    adapter: Any, publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(federal_grants, "_MAX_ROWS", 20)
    first = date(2015, 1, 1)
    days = [f"{first + timedelta(days=number):%m/%d/%Y}" for number in range(700)]
    publisher.hits = [
        _hit(number, "Old", closeDate=day, oppStatus="archived")
        for number, day in enumerate(days, 1)
    ]
    publisher.hits.append(_hit(900, "No date", closeDate="", oppStatus="archived"))
    options = {"status": ["archived"], "closes_to": "2015-02-10", "details": False, "limit": 50}
    result = await call_adapter(adapter, SEARCH, options | {"closes_from": "2015-02-01"})
    assert sorted(map(int, _ids(result))) == list(range(32, 42))
    assert result.data["total"] == 10
    assert "may be missing" not in result.data["note"]
    assert len(publisher.searches) == 1
    cut = await call_adapter(adapter, SEARCH, options)
    assert cut.data["total"] is None
    assert cut.data["note"].startswith("Only 20 of 701 matches were read")
    options = {"status": ["archived"], "closes_to": "2014-01-01", "details": False}
    none = await call_adapter(adapter, SEARCH, options)
    assert none.data["note"].startswith("701 rows fit the other filters, but none has a date")


async def test_posted_window_and_newest(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = [
        _hit(1, "A", openDate="01/03/2027"),
        _hit(2, "B", openDate="01/09/2027"),
        _hit(3, "C", openDate="01/02/2027"),
    ]
    options = {"posted_within_days": 7, "sort": "newest", "details": False}
    result = await call_adapter(adapter, SEARCH, options)
    assert _ids(result) == ["2", "1"]


async def test_posted_window_reads_the_newest_rows(
    adapter: Any, publisher: Publisher, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(federal_grants, "_MAX_ROWS", 3)
    publisher.hits = [
        *_numbered(1, 2, 3, openDate="01/01/2020"),
        *_numbered(4, 5, openDate="01/09/2027", closeDate=""),
    ]
    result = await call_adapter(adapter, SEARCH, {"posted_within_days": 7, "details": False})
    assert _ids(result) == ["4", "5"]
    assert result.data["total"] == 2
    assert "may be missing" not in result.data["note"]


async def test_cut_list_says_so(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2)
    publisher.hit_count = 16_000
    result = await call_adapter(adapter, SEARCH, {"details": False})
    assert "Only 2 of 16,000 matches were read" in result.data["note"]
    assert result.data["total"] == 16_000


async def test_pages(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2, 3)
    first = await call_adapter(adapter, SEARCH, {"limit": 2, "details": False})
    assert (first.data["next_offset"], first.page.next_cursor) == (2, "2")
    options = {"limit": 2, "offset": 2, "details": False}
    second = await call_adapter(adapter, SEARCH, options)
    assert _ids(first) + _ids(second) == ["1", "2", "3"]
    assert second.page.next_cursor is None
    past = await call_adapter(adapter, SEARCH, {"offset": 50, "min_award": 5})
    assert past.data["note"].startswith("The offset is past the last of 3 rows")


async def test_amount_filter_counts_what_it_tested(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(*range(1, 7))
    for number, ceiling in ((1, "100"), (2, "0"), (3, "500"), (4, "900"), (5, "none"), (6, "500")):
        publisher.records[number] = _record(number, awardCeiling=ceiling)
    options = {"min_award": 500, "limit": 2}
    result = await call_adapter(adapter, SEARCH, options)
    assert _ids(result) == ["3", "4"]
    assert result.data["total"] is None
    assert result.data["next_offset"] == 4
    assert "so 4 of 6 candidates were opened" in result.data["note"]
    assert "1 state no such amount" in result.data["note"]
    rest = await call_adapter(adapter, SEARCH, options | {"offset": 4})
    assert _ids(rest) == ["6"]
    whole = await call_adapter(adapter, SEARCH, {"min_award": 500, "max_award": 500})
    assert _ids(whole) == ["3", "6"]
    assert whole.data["total"] == 2
    small = await call_adapter(adapter, SEARCH, {"max_award": 100})
    assert _ids(small) == ["1"]


async def test_total_funding_filter(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2, 3)
    for number, total in ((1, "4999"), (2, "5000"), (3, None)):
        publisher.records[number] = _record(number, estimatedFunding=total, awardCeiling="none")
    result = await call_adapter(adapter, SEARCH, {"min_total_funding": 5000})
    assert _ids(result) == ["2"]


async def test_amount_filter_stops_at_its_limit(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(*range(1, 101))
    publisher.records = {number: _record(number) for number in range(1, 101)}
    result = await call_adapter(adapter, SEARCH, {"min_award": 10**9})
    assert len(publisher.opened) == 80
    assert result.data["next_offset"] == 80
    assert result.data["note"].startswith("None of the opportunities tested has a stated amount")


async def test_one_failed_row_is_kept_and_named(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2)
    publisher.records[1] = _record(1)
    publisher.broken = {2}
    result = await call_adapter(adapter, SEARCH, {})
    assert _ids(result) == ["1", "2"]
    assert "Details of 1 row could not be read" in result.data["note"]
    assert result.cache_ttl_seconds == 0
    # The listing itself was read, so it stays when no detail page opens.
    publisher.broken = {1, 2}
    result = await call_adapter(adapter, SEARCH, {})
    assert _ids(result) == ["1", "2"]
    assert "Details of 2 rows could not be read" in result.data["note"]
    with pytest.raises(UpstreamError, match="could not read this opportunity"):
        await call_adapter(adapter, SEARCH, {"min_award": 100})


async def test_amount_filter_with_an_unread_row(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = _numbered(1, 2, 3)
    publisher.records = {number: _record(number) for number in (1, 3)}
    publisher.broken = {2}
    result = await call_adapter(adapter, SEARCH, {"min_award": 100})
    assert _ids(result) == ["1", "3"]
    assert result.data["total"] is None
    assert "Details of 1 row could not be read" in result.data["note"]
    assert "so 2 of 3 candidates were opened" in result.data["note"]


async def test_forecast_fields(adapter: Any, publisher: Publisher) -> None:
    record = _record(1)
    notice = record["synopsis"]
    record["forecast"] = {
        **{
            key: value
            for key, value in notice.items()
            if key not in ("responseDate", "synopsisDesc")
        },
        "forecastDesc": "Planned vans",
        "awardCeiling": "999999999",
        "estApplicationResponseDate": "Jan 09, 2027 12:00:00 AM EST",
        "estSynopsisPostingDate": "Nov 01, 2026 12:00:00 AM EDT",
        "fiscalYear": 2027,
    }
    record |= {"docType": "forecast", "ost": "FORECASTED"}
    publisher.hits = _numbered(1, oppStatus="forecasted", closeDate="")
    publisher.records[1] = record
    row = (await call_adapter(adapter, SEARCH, {})).data["opportunities"][0]
    assert row["status"] == "forecasted"
    assert row["deadline"] is None
    assert row["expected_deadline"] == "2027-01-09"
    assert row["expected_posting"] == "2026-11-01"
    assert row["fiscal_year"] == 2027
    assert row["summary"] == "Planned vans"
    assert "expected dates have passed" in row["forecast_warning"]
    assert "all nines" in row["amount_warning"]
    record["forecast"]["estApplicationResponseDate"] = "Jan 10, 2027 12:00:00 AM EST"
    row = (await call_adapter(adapter, SEARCH, {})).data["opportunities"][0]
    assert "forecast_warning" not in row


async def test_words_found_elsewhere(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["(transit)"] = _numbered(1)
    publisher.by_keyword["(helmets)"] = _numbered(1)
    publisher.records[1] = _record(1)
    row = (await call_adapter(adapter, SEARCH, {"query": "transit"})).data["opportunities"][0]
    assert (row["words_found_in"], row["mention"]) == ("eligibility_text", "Transit agencies.")
    row = (await call_adapter(adapter, SEARCH, {"query": "helmets"})).data["opportunities"][0]
    assert row["words_found_in"] == "likely an attached document"
    assert "mention" not in row


async def test_a_text_with_one_of_two_words(adapter: Any, publisher: Publisher) -> None:
    publisher.by_keyword["((water) AND (pipes)) OR ((waterpipes))"] = _numbered(1, 2)
    publisher.records[1] = _record(1, synopsisDesc="Clean water for all")
    publisher.records[2] = _record(2, synopsisDesc="Water.", applicantEligibilityDesc="Pipe owners")
    result = await call_adapter(adapter, SEARCH, {"query": "water pipes"})
    one, two = result.data["opportunities"]
    assert one["words_found_in"] == "likely an attached document"
    assert (one["words_in_text"], one["words_not_in_text"]) == (["water"], ["pipes"])
    assert "mention" not in one
    assert two["words_found_in"] == "spread over the title and the text"


@pytest.mark.parametrize(
    ("query", "title", "how"),
    [
        ("engines", "Naval Engineering Education", "all_words"),
        ("engines", "Diesel engine swaps", "title"),
        ("parking", "Parkinson studies", "all_words"),
        ("cameras", "Cameroon exchange", "all_words"),
        ("batteries", "Battery storage", "title"),
        ("community", "Communities at work", "title"),
        ("broad band", "Rural broadband", "title"),
        ("gas", "GA state office", "all_words"),
    ],
)
async def test_title_has_the_same_word(
    adapter: Any, publisher: Publisher, query: str, title: str, how: str
) -> None:
    words, _ = federal_grants._words(query)
    publisher.by_keyword[federal_grants._all_words(words)] = [_hit(1, title)]
    result = await call_adapter(adapter, SEARCH, {"query": query, "details": False})
    assert result.data["opportunities"][0]["matched_on"] == how


async def test_get_full_record(adapter: Any, publisher: Publisher) -> None:
    old = _record(7)["synopsis"] | {
        "estimatedFunding": "50000",
        "responseDate": "Jan 20, 2027 12:00:00 AM EST",
        "modComments": "Fixed total",
    }
    package = {
        "packageId": "PKG1",
        "openingDate": "2026-12-01",
        "closingDate": "Feb 09, 2027 12:00:00 AM EST",
        "expectedApplicationCount": 40,
        "contactInfo": "Pat Example\r\n202-555-0100",
    }
    publisher.records[7] = _record(7) | {
        "synopsisAttachmentFolders": [
            {
                "folderName": "Full Announcement",
                "synopsisAttachments": [
                    {
                        "fileName": "NOFO.pdf",
                        "fileDescription": "The notice",
                        "mimeType": "application/pdf",
                        "fileLobSize": 1200,
                        "createdDate": "Dec 01, 2026 09:00:00 AM EST",
                    }
                ],
            }
        ],
        "synopsisDocumentURLs": [
            {"docUrl": "https://example.org/faq", "description": "FAQ"},
            {"docUrl": "N/A"},
        ],
        "closedOpportunityPkgs": [package],
        "relatedOpps": [{"sourceOpportunityId": 7, "opportunityId": 6, "opportunityNum": "EX-6"}],
        "opportunityHistoryDetails": [{"revision": 0, "synopsis": old}],
    }
    result = await call_adapter(adapter, GET, {"opportunity_id": 7})
    row = result.data["opportunity"]
    assert row["description"] == ("Buys clean buses.\nSee the page (https://example.org/x) – now.")
    assert row["agency"] == "DOT - Federal Transit Administration"
    assert (row["deadline"], row["first_deadline"]) == ("2027-02-09", "2027-01-20")
    assert row["archive_date"] == "2027-03-11"
    assert row["award_basis"] == "Discretionary"
    assert row["assistance_listings"] == [{"number": "20.526", "program": "Buses"}]
    assert row["documents"] == [
        {
            "folder": "Full Announcement",
            "name": "NOFO.pdf",
            "description": "The notice",
            "file_type": "application/pdf",
            "bytes": 1200,
            "added": "2026-12-01",
        }
    ]
    assert row["links"] == [{"url": "https://example.org/faq", "description": "FAQ"}]
    packages = row["application_packages"]
    assert (packages[0]["open"], packages[0]["closes"]) == (False, "2027-02-09")
    assert packages[0]["applications_expected"] == 40
    assert packages[0]["contact_label"]
    assert row["related_opportunities"][0]["opportunity_id"] == "6"
    version = row["earlier_versions"][0]
    assert (version["total_funding"], version["deadline"]) == (50_000, "2027-01-20")
    assert version["change"] == "Fixed total"
    assert "staff-login" not in json.dumps(result.data)
    assert result.source_urls[1] == "https://www.grants.gov/search-results-detail/7"
    assert result.primitives[0].content == row["description"]


async def test_get_escaped_html(adapter: Any, publisher: Publisher) -> None:
    publisher.records[1] = _record(1, synopsisDesc="Up to &lt;p&gt;five&lt;/p&gt; if &lt;$18,000")
    row = (await call_adapter(adapter, GET, {"opportunity_id": "1"})).data["opportunity"]
    assert row["description"].split() == ["Up", "to", "five", "if", "<$18,000"]


async def test_contact_with_words_for_numbers(adapter: Any, publisher: Publisher) -> None:
    publisher.records[1] = _record(
        1, agencyContactPhone="Please use email", agencyContactEmail="See notice"
    )
    page = "https://www.grants.gov/search-results-detail/1"
    row = (await call_adapter(adapter, GET, {"opportunity_id": page})).data["opportunity"]
    assert "phone" not in row["contact"] and "email" not in row["contact"]
    assert row["contact"]["phone_as_published"] == "Please use email"
    assert row["contact"]["email_as_published"] == "See notice"
    publisher.records[1] = _record(1, agencyContactPhone="0000000000")
    row = (await call_adapter(adapter, GET, {"opportunity_id": page})).data["opportunity"]
    assert "phone" not in row["contact"]


async def test_get_by_number(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = [
        _hit(1, "Old", number="EX-A", oppStatus="archived"),
        _hit(2, "New", number="EX-A"),
        _hit(9, "Newer but closed", number="EX-A", oppStatus="closed"),
    ]
    publisher.records[2] = _record(2)
    result = await call_adapter(adapter, GET, {"number": "ex-a"})
    assert result.data["opportunity"]["opportunity_id"] == "2"
    assert "3 opportunities share this number" in result.data["note"]
    assert "9, 1." in result.data["note"]


@pytest.mark.parametrize("typed", ["ex 77 b", "EX 77-B", "ex77b", '"EX-77-B"'])
async def test_get_by_number_typed_loosely(adapter: Any, publisher: Publisher, typed: str) -> None:
    # The live service finds a hyphenated number by its joined form, not by its spaced form.
    publisher.by_keyword['"ex77b"'] = [
        _hit(3, "Mentions it", number="EX-78"),
        _hit(4, "It", number="Ex-77-b"),
    ]
    publisher.records[4] = _record(4)
    result = await call_adapter(adapter, GET, {"number": typed})
    assert result.data["opportunity"]["opportunity_id"] == "4"


async def test_get_by_number_with_spaces_for_hyphens(adapter: Any, publisher: Publisher) -> None:
    publisher.hits = [_hit(4, "It", number="EX-77-B")]
    publisher.records[4] = _record(4)
    result = await call_adapter(adapter, GET, {"number": "ex 77 b"})
    assert result.data["opportunity"]["opportunity_id"] == "4"


async def test_deadline_texts(adapter: Any, publisher: Publisher) -> None:
    first = {"originalDueDateDesc": "No applications yet."}
    publisher.records[1] = _record(1, responseDateDesc="undefined") | first
    row = (await call_adapter(adapter, GET, {"opportunity_id": "1"})).data["opportunity"]
    assert (row["deadline_text"], row["first_deadline_text"]) == (None, "No applications yet.")
    publisher.records[1] = _record(1, responseDateDesc="No applications yet.") | first
    row = (await call_adapter(adapter, GET, {"opportunity_id": "1"})).data["opportunity"]
    assert row["first_deadline_text"] is None


@pytest.mark.parametrize("options", [{"number": "NOPE-1"}, {"opportunity_id": "404"}])
async def test_get_missing(adapter: Any, options: dict[str, str]) -> None:
    with pytest.raises(ResourceNotFound, match=r"Grants\.gov has no"):
        await call_adapter(adapter, GET, options)


@pytest.mark.parametrize(
    "reply",
    [
        httpx.Response(500, json={"message": "Internal server error"}),
        httpx.Response(200, json={"errorcode": 1, "msg": "failed", "data": {"oppHits": []}}),
        httpx.Response(200, json={"errorcode": 0, "data": {"message": "No response received"}}),
        httpx.Response(
            200, json={"errorcode": 0, "data": {"oppHits": [], "errorMsgs": ["Bad request"]}}
        ),
    ],
)
async def test_publisher_errors(settings: Settings, json_transport: Any, reply: Any) -> None:
    http = HttpGateway(settings, transport=json_transport(lambda _: reply), resolve_dns=False)
    with pytest.raises(UpstreamError):
        await call_adapter(build_adapters(settings, http)[0], SEARCH, {})


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (SEARCH, {"limit": 51}),
        (SEARCH, {"offset": 10_001}),
        (SEARCH, {"status": ["posted"]}),
        (SEARCH, {"status": []}),
        (SEARCH, {"min_award": 9, "max_award": 8}),
        (SEARCH, {"min_award": 10**12}),
        (SEARCH, {"closes_from": "2027-02-01", "closes_to": "2027-01-01"}),
        (SEARCH, {"closing_within_days": 5, "closes_to": "2027-01-01"}),
        (SEARCH, {"closing_within_days": 3_651}),
        (SEARCH, {"assistance_listing": "66"}),
        (SEARCH, {"keywords": "bus"}),
        (SEARCH, {"query": "水道管"}),
        (SEARCH, {"query": "!!!"}),
        (GET, {}),
        (GET, {"opportunity_id": "1", "number": "EX-1"}),
        (GET, {"opportunity_id": "EX-1"}),
        (GET, {"opportunity_id": "0"}),
        (GET, {"number": "---"}),
    ],
)
def test_bad_options(adapter: Any, capability: str, options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        adapter.capability(capability).input_model.model_validate(options)


def test_descriptor(adapter: Any) -> None:
    assert adapter.descriptor.id == "grants-gov"
    assert "not endorsed or certified" in adapter.descriptor.license
    assert adapter.primitive_capabilities() == {c.id for c in adapter.descriptor.capabilities}
