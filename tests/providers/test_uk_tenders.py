from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.http import HttpGateway
from pergamon.providers import uk_tenders
from pergamon.providers.uk_tenders import _LONDON, build_adapters

PATH = "/api/1.0/ocdsReleasePackages"
TENDERS = "tenders.search"
AWARDS = "awards.search"
GET = "notices.get"
# A Thursday. The usual window is Friday 4 December to Thursday 10 December.
NOW = datetime(2026, 12, 10, 15, 0, tzinfo=_LONDON)

Json = dict[str, Any]


@pytest.fixture(autouse=True)
def _fixed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(HttpGateway, "_retry_delay", lambda *_: 0.0)
    monkeypatch.setattr(uk_tenders, "_now", lambda: NOW)


def _party(name: str, number: str, role: str, **changes: Any) -> Json:
    party = {
        "name": name,
        "id": f"GB-PPON-{number}",
        "identifier": {"scheme": "GB-PPON", "id": number},
        "address": {
            "streetAddress": "1 High Street",
            "locality": "Leeds",
            "postalCode": "LS1 1AA",
            "region": "UKE42",
            "countryName": "United Kingdom",
        },
        "contactPoint": {"email": f"{number.lower()}@example.org"},
        "roles": [role],
        "details": {"url": f"https://{number.lower()}.example.org"},
    }
    return party | changes


LEEDS = _party(
    "Leeds City Council",
    "LCC",
    "buyer",
    contactPoint={
        "name": "Robin Example",
        "email": "buying@example.org",
        "telephone": "+44 113 555 0100",
    },
    details={
        "url": "https://leeds.example.org",
        "classifications": [{"id": "x", "description": "Public authority"}],
    },
)
MOD = _party("Ministry of Defence", "MOD", "buyer")
HELPER = _party("Shared Buying Office", "SBO", "procuringEntity", roleDetails="Runs the tender")


def _items(code: str, name: str, *regions: str) -> list[Json]:
    return [
        {
            "id": "1",
            "relatedLot": "1",
            "additionalClassifications": [{"scheme": "CPV", "id": code, "description": name}],
            "deliveryAddresses": [{"region": region} for region in regions],
        }
    ]


def _doc(number: str, code: str, name: str) -> Json:
    return {
        "id": number,
        "documentType": "x",
        "noticeType": code,
        "description": f"{name} on Find a Tender",
        "url": f"https://www.find-tender.service.gov.uk/Notice/{number}",
    }


def _release(
    number: int, when: str, tag: str, title: str, buyer: Json = LEEDS, **more: Any
) -> Json:
    key = f"{number:06d}-2026"
    code, name = {
        "tender": ("UK4", "Tender notice"),
        "tenderUpdate": ("UK4", "Tender notice"),
        "planning": ("UK2", "Preliminary market engagement notice"),
        "tenderCancellation": ("UK12", "Procurement termination notice"),
    }.get(tag, ("UK7", "Contract details notice"))
    tender: Json = {
        "id": f"REF-{number}",
        "title": title,
        "status": "active",
        "documents": [_doc(key, code, name)],
    }
    tender |= more.pop("tender", {})
    release = {
        "id": key,
        "ocid": more.pop("ocid", f"ocds-h6vhtk-{number:06x}"),
        "date": when,
        "tag": [tag, "contract"] if tag == "award" else [tag],
        "buyer": {"id": buyer["id"], "name": buyer["name"]},
        "parties": [buyer, *more.pop("parties", [])],
        "tender": tender,
    }
    return release | more


def _award(number: int, when: str, title: str, winner: str, end: str | None, **more: Any) -> Json:
    party = _party(winner, f"S{number}", "supplier", **more.pop("party", {}))
    period = {"startDate": "2027-01-01T00:00:00Z"} | (
        {"endDate": f"{end}T23:59:59Z"} if end else {}
    )
    contract = {
        "id": "1",
        "awardID": "1",
        "title": f"{title} contract",
        "status": "active",
        "period": period,
        "value": {"amount": number * 1000, "amountGross": number * 1200, "currency": "GBP"},
        "dateSigned": "2026-12-01T00:00:00Z",
    } | more.pop("contract", {})
    award = {
        "id": "1",
        "status": "active",
        "mainProcurementCategory": "services",
        "relatedLots": ["1"],
        "suppliers": [{"id": party["id"], "name": winner}],
        "items": _items("90910000", "Cleaning services", "UKI"),
    } | more.pop("award", {})
    return _release(
        number,
        when,
        "award",
        title,
        parties=[party, *more.pop("parties", [])],
        awards=[award],
        contracts=[contract],
        **more,
    )


def _releases() -> list[Json]:
    cleaning = {
        "description": "Daily cleaning of 12 offices. " + "Long text. " * 100,
        "value": {"amount": 100000, "amountGross": 120000, "currency": "GBP"},
        "mainProcurementCategory": "services",
        "tenderPeriod": {"endDate": "2027-01-15T12:00:00Z"},
        "enquiryPeriod": {"endDate": "2027-01-05T12:00:00Z"},
        "awardPeriod": {"endDate": "2027-02-01T23:59:59Z"},
        "submissionMethodDetails": "Apply at https://apply.example.org",
        "procurementMethodDetails": "Open procedure",
        "items": _items("90910000", "Cleaning services", "UKE42"),
        "lots": [
            {
                "id": "1",
                "title": "North offices",
                "value": {"amount": 60000, "currency": "GBP"},
                "contractPeriod": {
                    "startDate": "2027-04-01T00:00:00+01:00",
                    "endDate": "2030-03-31T23:59:59+01:00",
                    "maxExtentDate": "2032-03-31T23:59:59+01:00",
                },
                "renewal": {"description": "Two more years"},
                "suitability": {"sme": True},
                "awardCriteria": {
                    "criteria": [{"name": "Price", "numbers": [{"number": 60}, {"number": 1e999}]}]
                },
            },
            {"id": "2", "contractPeriod": {"endDate": "2029-03-31T23:59:59+01:00"}},
        ],
        "recurrence": {"dates": [{"startDate": "2029-10-01T00:00:00+01:00"}]},
    }
    return [
        _release(
            100,
            "2026-12-09T14:00:00Z",
            "tender",
            "Office Cleaning",
            tender=cleaning,
            parties=[HELPER],
        ),
        _release(
            101,
            "2026-12-08T10:00:00Z",
            "tender",
            "IT Support Desk",
            MOD,
            tender={
                "description": "Help with it all",
                "expressionOfInterestDeadline": "2026-12-20T12:00:00Z",
                "items": _items("72000000", "IT services", "UK"),
            },
        ),
        _release(
            102,
            "2026-12-08T09:00:00Z",
            "tender",
            "Tea for it all",
            tender={
                "description": "Cleaner cups",
                "tenderPeriod": {"endDate": "2026-12-10"},
                "value": {"amountGross": 5000, "currency": "GBP"},
            },
        ),
        _release(
            103,
            "2026-12-07T09:00:00Z",
            "tender",
            "Window cleaners",
            tender={"tenderPeriod": {"endDate": "2026-12-09T12:00:00Z"}},
        ),
        _release(
            104,
            "2026-12-07T08:00:00Z",
            "planning",
            "Cleaning robots",
            planning={
                "milestones": [
                    {
                        "type": "engagement",
                        "description": "Meet the market",
                        "dueDate": "2027-01-08T23:59:59Z",
                    }
                ]
            },
            tender={
                "status": "planned",
                "communication": {"futureNoticeDate": "2027-03-01T23:59:59Z"},
                "tenderPeriod": {"endDate": "2027-04-01T23:59:59+01:00"},
            },
        ),
        # Announced, opened and then cancelled in one window.
        _release(105, "2026-12-04T09:00:00Z", "tender", "Cleaning of drains"),
        _release(
            106,
            "2026-12-05T09:00:00Z",
            "tenderCancellation",
            "Cleaning of drains",
            ocid=f"ocds-h6vhtk-{105:06x}",
        ),
        # An older notice under the rules before 2025 and its correction.
        _release(
            107,
            "2026-12-04T10:00:00Z",
            "tender",
            "Bridge painting",
            tender={
                "documents": [],
                "description": "Paint two bridges",
                "tenderPeriod": {"endDate": "2026-12-17T12:00:00Z"},
                "classification": {"scheme": "CPV", "id": "45442100", "description": "Painting"},
                "items": [{"id": "1", "deliveryAddresses": [{"region": "UKM75"}]}],
                "lots": [{"id": "1", "description": "Rust removal"}],
            },
        ),
        _release(
            108,
            "2026-12-08T12:00:00Z",
            "tenderUpdate",
            "Bridge painting",
            ocid=f"ocds-h6vhtk-{107:06x}",
            tender={
                "documents": [],
                "status": None,
                "amendments": [
                    {
                        "description": "More time",
                        "unstructuredChanges": [
                            {
                                "where": {"section": "IV.2.2", "label": "Time limit"},
                                "oldValue": {"date": "2026-12-17T12:00:00Z"},
                                "newValue": {"date": "2026-12-21T12:00:00Z"},
                            }
                        ],
                    }
                ],
            },
        ),
        _award(
            200,
            "2026-12-08T10:00:00Z",
            "School cleaning",
            "Brightwell Ltd",
            "2028-12-31",
            party={
                "identifier": {"scheme": "GB-COH", "id": "1234567"},
                "details": {"scale": "sme", "vcse": False},
            },
            contract={
                "period": {
                    "startDate": "2027-01-01T00:00:00Z",
                    "endDate": "2028-12-31T23:59:59Z",
                    "maxExtentDate": "2030-12-31T23:59:59Z",
                },
                "renewal": {"description": "Two years more"},
            },
            tender={"procurementMethodRationale": "Only one could do it"},
            bids={
                "statistics": [
                    {"measure": "finalStageBids", "value": 1, "relatedLot": "1"},
                    {"measure": "bids", "value": 9, "relatedLot": "2"},
                    {"measure": "bids", "value": 4, "relatedLot": "1"},
                ],
                "details": [
                    {
                        "relatedLots": ["1"],
                        "tenderers": [
                            {"id": "GB-PPON-S200", "name": "Brightwell Ltd"},
                            {"id": "GB-PPON-T1", "name": "Second Place Ltd"},
                        ],
                    }
                ],
            },
            relatedProcesses=[
                {"relationship": ["framework"], "identifier": "ocds-h6vhtk-0000ff"},
                {"relationship": ["prior"], "identifier": "ocds-h6vhtk-0000fe"},
            ],
        ),
        # The first notice of the same contract, with an older value.
        _award(
            199,
            "2026-12-05T10:00:00Z",
            "School cleaning",
            "Brightwell Ltd",
            "2027-12-31",
            ocid=f"ocds-h6vhtk-{200:06x}",
            award={"suppliers": [{"id": "GB-PPON-S200", "name": "Brightwell Ltd"}]},
        ),
        _award(201, "2026-12-07T10:00:00Z", "Lift repair", "Jo Example", None, buyer=MOD),
        _award(
            202,
            "2026-12-07T09:00:00Z",
            "Carpet shampoo",
            "BRIGHTWELL PLC",
            "2027-06-30",
            award={
                "suppliers": [
                    *({"id": f"x{n}", "name": f"Firm {n} Ltd"} for n in range(11)),
                    {"id": "GB-PPON-S202", "name": "BRIGHTWELL PLC"},
                ]
            },
        ),
        _award(
            203,
            "2026-12-07T07:00:00Z",
            "Approved cleaners",
            "Listed Ltd",
            "2027-06-30",
            tender={"documents": [_doc("000203-2026", "UK14", "Dynamic market notice")]},
        ),
        _release(
            204,
            "2026-12-07T06:00:00Z",
            "award",
            "Nobody won cleaning",
            awards=[{"id": "1", "status": "cancelled"}],
        ),
        _release(300, "2026-12-03T23:59:59Z", "tender", "Cleaning one day too old"),
    ]


class Site:
    """The site: newest first, one page at a time, by London clock time."""

    def __init__(self, releases: list[Json] | None = None, page: int = 100) -> None:
        self.releases = _releases() if releases is None else releases
        self.page = page
        self.asked: list[dict[str, str]] = []
        self.paths: list[str] = []
        self.refuse_after = 10_000
        self.refusal = httpx.Response(429, headers={"Retry-After": "120"}, text="Too many")

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.paths.append(request.url.path)
        params = dict(request.url.params)
        self.asked.append(params)
        assert request.url.host == "www.find-tender.service.gov.uk"
        if len(self.asked) > self.refuse_after:
            return self.refusal
        if wanted := request.url.path.removeprefix(PATH).strip("/"):
            found = [r for r in self.releases if wanted in (r["id"], r["ocid"])]
            return self._send({"releases": found}, 200 if found else 404)
        assert set(params) <= {"limit", "updatedFrom", "updatedTo", "cursor"}
        assert params["limit"] == "100"

        def local(release: Json) -> str:
            return (
                f"{datetime.fromisoformat(release['date']).astimezone(_LONDON):%Y-%m-%dT%H:%M:%S}"
            )

        found = sorted(
            (r for r in self.releases if params["updatedFrom"] <= local(r) <= params["updatedTo"]),
            key=local,
            reverse=True,
        )
        at = int(params.get("cursor", "0"))
        body: Json = {"releases": found[at : at + self.page]}
        if at + self.page < len(found):
            body["links"] = {"next": f"https://elsewhere.example/?limit=5&cursor={at + self.page}"}
        return self._send(body)

    @staticmethod
    def _send(body: Json, status: int = 200) -> httpx.Response:
        # The service writes no limit as 1e9999, which Python reads as infinity.
        return httpx.Response(status, text=json.dumps(body).replace("Infinity", "1e9999"))


def _adapter(settings: Settings, site: Any) -> Any:
    http = HttpGateway(settings, transport=httpx.MockTransport(site), resolve_dns=False)
    return build_adapters(settings, http)[0]


async def _ask(settings: Settings, capability: str, site: Any = None, **options: Any) -> Any:
    return await call_adapter(_adapter(settings, site or Site()), capability, options)


def _titles(result: Any) -> list[str]:
    return [row["title"] for row in result.data["records"]]


def _notes(result: Any) -> str:
    return " ".join(result.data["notes"])


@pytest.mark.asyncio
async def test_an_open_tender_shows_value_deadline_and_contact(settings: Settings) -> None:
    site = Site()
    result = await _ask(settings, TENDERS, site, query="cleaning")
    # The second one says cleaner in its description and closes at the end of today.
    assert _titles(result) == ["Office Cleaning", "Tea for it all"]
    row = result.data["records"][0]
    assert row["matched_in"] == "title"
    assert result.data["records"][1]["matched_in"] == "description"
    assert row["id"] == "uk-find-a-tender:000100-2026"
    assert row["url"] == "https://www.find-tender.service.gov.uk/Notice/000100-2026"
    assert row["organization"] == "Leeds City Council"
    assert row["buyer_contact"] == {
        "name": "Robin Example",
        "email": "buying@example.org",
        "telephone": "+44 113 555 0100",
    }
    assert "named person" in row["contact_label"]
    assert row["buyer_type"] == "Public authority"
    assert row["other_buyers"][0]["role"] == "Runs the tender"
    assert (row["value"], row["value_including_vat"], row["currency"]) == (100000, 120000, "GBP")
    assert (row["deadline"], row["deadline_for"]) == ("2027-01-15T12:00:00Z", "tender")
    assert row["questions_by"] == "2027-01-05T12:00:00Z"
    assert row["award_expected_by"] == "2027-02-01"
    assert (row["start_date"], row["end_date"]) == ("2027-04-01", "2030-03-31")
    assert (row["latest_end_date"], row["extension"]) == ("2032-03-31", "Two more years")
    assert row["tender_again_on"] == ["2029-10-01"]
    assert (row["notice_code"], row["notice_type"]) == ("UK4", "Tender notice")
    assert (row["cpv_codes"], row["cpv_names"]) == (["90910000"], ["Cleaning services"])
    assert (row["location"], row["lot_count"]) == ("Yorkshire and the Humber", 2)
    assert row["suitable_for_small_business"] is True
    assert "suitable_for_charity" not in row
    assert row["how_to_apply"] == "Apply at https://apply.example.org"
    assert len(row["summary"]) < 710 and row["summary"].endswith(" ...")
    assert result.data["records"][1]["value"] == 5000
    assert result.source_urls[0].startswith("https://www.find-tender.service.gov.uk" + PATH)
    item = result.primitives[0]
    assert (item.kind, item.title) == ("document", "Office Cleaning")
    assert item.attributes["deadline"] == "2027-01-15T12:00:00Z"


@pytest.mark.asyncio
async def test_x1_the_printed_text_of_a_buyer_website_is_kept(settings: Settings) -> None:
    printed = "www.leeds.example.org and www.york.example.org"
    site = Site()
    for release in site.releases:
        for party in release["parties"]:
            party["details"]["url"] = printed
    result = await _ask(settings, TENDERS, site, query="cleaning")
    row = result.data["records"][0]
    assert row["buyer_website"] == "www.leeds.example.org"
    assert row["buyer_website_text"] == printed


@pytest.mark.asyncio
async def test_the_answer_says_which_days_it_read(settings: Settings) -> None:
    site = Site()
    result = await _ask(settings, TENDERS, site, query="cleaning")
    window = result.data["window"]
    assert window["from"] == "2026-12-04T00:00:00+00:00"
    assert window["to"] == NOW.isoformat()
    assert (window["complete"], window["percent_read"]) == (True, 100)
    assert window["notices_read"] == len(site.releases) - 1
    assert window["next_published_to"] == "2026-12-03"
    assert "from 4 December 2026 00:00 to 10 December 2026 15:00" in _notes(result)
    assert "closed and are left out: 1." in _notes(result)
    assert "cancelled them: 1." in _notes(result)
    # Working days are read in halves, and weekend days whole.
    parts = {(a["updatedFrom"][5:], a["updatedTo"][5:]) for a in site.asked}
    assert ("12-09T13:00:00", "12-09T23:59:59") in parts
    assert ("12-09T00:00:00", "12-09T12:59:59") in parts
    assert ("12-05T00:00:00", "12-05T23:59:59") in parts
    assert len(parts) == len(site.asked) == 12
    assert result.cache_ttl_seconds is None


@pytest.mark.asyncio
async def test_pages_are_followed_and_kept(settings: Settings) -> None:
    site = Site(page=1)
    adapter = _adapter(settings, site)
    first = await call_adapter(adapter, TENDERS, {"stage": "all"})
    assert first.data["window"]["notices_read"] == len(site.releases) - 1
    pages = len(site.asked)
    assert "2" in {a.get("cursor") for a in site.asked}
    again = await call_adapter(adapter, AWARDS, {})
    assert len(site.asked) == pages
    assert again.data["total"] == 3


@pytest.mark.asyncio
async def test_today_is_read_again_later(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    site = Site()
    adapter = _adapter(settings, site)
    await call_adapter(adapter, TENDERS, {"days": 2})
    start = time.monotonic()
    monkeypatch.setattr(uk_tenders.time, "monotonic", lambda: start + 1000)
    monkeypatch.setattr(uk_tenders, "_now", lambda: NOW + timedelta(seconds=1000))
    site.asked.clear()
    result = await call_adapter(adapter, TENDERS, {"days": 2})
    # The morning of today ended two hours ago, so only the afternoon can still change.
    assert [a["updatedFrom"] for a in site.asked] == ["2026-12-10T13:00:00"]
    assert result.data["window"]["to"] == (NOW + timedelta(seconds=1000)).isoformat()


@pytest.mark.asyncio
async def test_a_refusal_gives_a_partial_answer_that_says_so(settings: Settings) -> None:
    site = Site()
    site.refuse_after = 5
    adapter = _adapter(settings, site)
    result = await call_adapter(adapter, TENDERS, {"query": "cleaning"})
    window = result.data["window"]
    # Five halves arrive: all of Thursday and Wednesday, and Tuesday afternoon.
    assert window["from"] == "2026-12-08T13:00:00+00:00"
    assert (window["complete"], window["asked_from"][:10]) == (False, "2026-12-04")
    assert window["percent_read"] == 31
    # Tuesday was cut at noon, so it is the next day to ask for.
    assert window["next_published_to"] == "2026-12-08"
    assert "This is 31 percent of the 7 days asked" in _notes(result)
    assert "set published_to to 2026-12-08" in _notes(result)
    assert "Matches from the other days are missing" in _notes(result)
    assert result.cache_ttl_seconds == 60
    # Until the wait is over the site is left alone.
    asked = len(site.asked)
    again = await call_adapter(adapter, TENDERS, {"query": "cleaning"})
    assert again.data["window"]["from"] == window["from"]
    assert len(site.asked) == asked


@pytest.mark.asyncio
async def test_a_failed_day_never_leaves_a_hole(settings: Settings) -> None:
    class Broken(Site):
        def __call__(self, request: httpx.Request) -> httpx.Response:
            if request.url.params.get("updatedFrom") == "2026-12-09T00:00:00":
                return httpx.Response(500)
            return super().__call__(request)

    result = await _ask(settings, TENDERS, Broken(), stage="all")
    assert result.data["window"]["from"] == "2026-12-09T13:00:00+00:00"
    assert _titles(result) == ["Office Cleaning"]
    assert "the site failed" in _notes(result)


@pytest.mark.asyncio
async def test_a_first_refusal_is_an_error(settings: Settings) -> None:
    site = Site()
    site.refuse_after = 0
    with pytest.raises(UpstreamRateLimited) as caught:
        await _ask(settings, TENDERS, site)
    assert caught.value.headers["Retry-After"] == "120"
    broken = Site()
    broken.refuse_after, broken.refusal = 0, httpx.Response(200, json={"error": "x"})
    with pytest.raises(UpstreamError, match="no list of notices"):
        await _ask(settings, TENDERS, broken)


@pytest.mark.asyncio
async def test_it_stops_before_the_site_has_to_refuse(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uk_tenders, "_PAGES_PER_SPELL", 6)
    monkeypatch.setattr(uk_tenders, "_PAGES_PER_PART", 1)
    site = Site()
    adapter = _adapter(settings, site)
    first = await call_adapter(adapter, TENDERS, {})
    assert len(site.asked) == 6
    assert first.data["window"]["complete"] is False
    assert "limits how fast" in _notes(first)
    with pytest.raises(UpstreamRateLimited, match="two minutes"):
        await call_adapter(adapter, TENDERS, {"published_to": "2026-11-20"})
    # Two minutes later the same search goes on from where it stopped.
    start = time.monotonic()
    monkeypatch.setattr(uk_tenders.time, "monotonic", lambda: start + 121)
    second = await call_adapter(adapter, TENDERS, {})
    assert len(site.asked) == 12
    assert second.data["window"]["complete"] is True


@pytest.mark.asyncio
async def test_running_parts_do_not_pass_the_page_limit(settings: Settings) -> None:
    class Busy(Site):
        """Every part of a day has three pages."""

        def __call__(self, request: httpx.Request) -> httpx.Response:
            self.asked.append(dict(request.url.params))
            at = int(request.url.params.get("cursor", "0")) + 1
            links = {"next": f"https://x.example/?cursor={at}"} if at < 3 else {}
            return self._send({"releases": [], "links": links})

    site = Busy()
    result = await _ask(settings, TENDERS, site, days=31)
    assert len(site.asked) == 27
    assert result.data["window"]["complete"] is False


@pytest.mark.asyncio
async def test_closing_soon_looks_at_older_notices(settings: Settings) -> None:
    site = Site()
    result = await _ask(settings, TENDERS, site, closing_within_days=14)
    assert result.data["window"]["to"][:10] == "2026-11-12"
    assert "window ends 28 days ago" in _notes(result)
    assert "less than a third" in _notes(result)
    assert "Set published_to to 2026-11-19" in _notes(result)
    assert "Nothing in this window matches" in _notes(result)
    result = await _ask(
        settings, TENDERS, closing_within_days=14, published_to="2026-12-10", sort="closing_first"
    )
    assert _titles(result) == ["Tea for it all", "IT Support Desk", "Bridge painting"]
    assert "window ends" not in _notes(result)
    old = await _ask(settings, TENDERS, published_to="2026-12-08")
    assert "Check a result with notices.get" in _notes(old)


@pytest.mark.asyncio
async def test_a_correction_updates_the_first_notice(settings: Settings) -> None:
    row = (await _ask(settings, TENDERS, query="bridges")).data["records"][0]
    assert (row["upstream_id"], row["earlier_notices"]) == ("000108-2026", ["000107-2026"])
    assert row["deadline"] == "2026-12-21T12:00:00Z"
    assert "deadline_label" not in row
    assert row["summary"] == "Paint two bridges"
    assert row["notice_type"] == "Change or correction to a notice"
    assert row["changes"][1] == {
        "section": "IV.2.2",
        "field": "Time limit",
        "old": "2026-12-17T12:00:00Z",
        "new": "2026-12-21T12:00:00Z",
    }
    # On its own it still counts as open, because it gives a new deadline.
    alone = (await _ask(settings, TENDERS, query="bridge painting", days=3)).data["records"][0]
    assert alone["deadline_for"] == "tender or request to take part"


@pytest.mark.asyncio
async def test_planned_buying_is_apart_from_open_tenders(settings: Settings) -> None:
    result = await _ask(settings, TENDERS, query="cleaning", stage="planned")
    assert _titles(result) == ["Cleaning robots"]
    row = result.data["records"][0]
    assert (row["deadline"], row["deadline_for"]) == ("2027-01-08T23:59:59Z", "market engagement")
    assert row["market_engagement"] == "Meet the market"
    assert row["tender_expected_on"] == "2027-03-01"
    assert row["planned_bid_deadline"] == "2027-04-01"
    everything = await _ask(settings, TENDERS, query="cleaning", stage="all")
    assert set(_titles(everything)) == {
        "Office Cleaning",
        "Window cleaners",
        "Cleaning robots",
        "Tea for it all",
    }


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({"query": "IT"}, ["IT Support Desk"]),
        ({"query": "it support contracts"}, ["IT Support Desk"]),
        ({"query": "painting, ICT"}, ["IT Support Desk", "Bridge painting"]),
        ({"query": "rust"}, ["Bridge painting"]),
        ({"query": "painting OR ICT"}, ["IT Support Desk", "Bridge painting"]),
        ({"query": "Cups Or Rust"}, ["Tea for it all", "Bridge painting"]),
        ({"query": "north offices"}, ["Office Cleaning"]),
        ({"buyer": "mod"}, ["IT Support Desk"]),
        ({"buyer": "Defence Ministry"}, ["IT Support Desk"]),
        ({"buyer": "shared buying"}, ["Office Cleaning"]),
        ({"cpv": "90900000-6"}, ["Office Cleaning"]),
        ({"cpv": "4544"}, ["Bridge painting"]),
        ({"region": "scotland"}, ["Bridge painting"]),
        ({"region": "UKE4"}, ["Tea for it all", "Office Cleaning"]),
        ({"region": "Yorkshire & Humber"}, ["Tea for it all", "Office Cleaning"]),
        ({"region": "East of England"}, []),
        ({"region": "England"}, ["Tea for it all", "Office Cleaning"]),
        ({"region": "UK", "cpv": "72"}, ["IT Support Desk"]),
        ({"min_value": 50000}, ["Office Cleaning"]),
        ({"max_value": 5000}, ["Tea for it all"]),
        ({"small_business": False}, ["Tea for it all", "IT Support Desk", "Bridge painting"]),
        ({"category": "services"}, ["Office Cleaning"]),
        ({"small_business": True}, ["Office Cleaning"]),
        ({"sort": "newest", "limit": 2}, ["Office Cleaning", "Bridge painting"]),
        ({"sort": "largest", "limit": 2}, ["Office Cleaning", "Tea for it all"]),
        ({"sort": "closing_first", "limit": 1, "offset": 1}, ["IT Support Desk"]),
    ],
)
@pytest.mark.asyncio
async def test_open_tender_filters(settings: Settings, options: Json, expected: list[str]) -> None:
    assert _titles(await _ask(settings, TENDERS, **options)) == expected


@pytest.mark.asyncio
async def test_east_of_england_is_not_the_north_east(settings: Settings) -> None:
    items = {"items": _items("90910000", "Cleaning services", "UKC11")}
    site = Site([_release(1, "2026-12-09T14:00:00Z", "tender", "Road signs", tender=items)])
    assert _titles(await _ask(settings, TENDERS, site, region="East of England")) == []
    assert _titles(await _ask(settings, TENDERS, site, region="North East")) == ["Road signs"]


@pytest.mark.asyncio
async def test_missing_facts_are_counted(settings: Settings) -> None:
    result = await _ask(settings, TENDERS, min_value=1, region="Scotland")
    assert result.data["total"] == 0
    assert "states no value: 2." in _notes(result)
    result = await _ask(settings, TENDERS, region="Wales")
    assert "states no region as narrow as the one asked: 1." in _notes(result)
    result = await _ask(settings, TENDERS, cpv="90")
    assert "states no category code: 1." in _notes(result)
    result = await _ask(settings, AWARDS, ends_before="2040-01-01")
    assert "states no end date: 1." in _notes(result)


@pytest.mark.asyncio
async def test_an_award_shows_winner_value_and_end(settings: Settings) -> None:
    result = await _ask(settings, AWARDS, query="cleaning", supplier="Brightwell")
    # Only the newest notice of a contract is shown.
    assert _titles(result) == ["School cleaning", "Carpet shampoo"]
    row = result.data["records"][0]
    assert row["upstream_id"] == "000200-2026"
    winner = row["suppliers"][0]
    assert (winner["name"], winner["company_number"]) == ("Brightwell Ltd", "01234567")
    assert (winner["size"], winner["contact"]) == ("small or medium", {"email": "s200@example.org"})
    assert "label" not in winner
    assert (row["value"], row["value_including_vat"]) == (200000, 240000)
    assert (row["start_date"], row["end_date"]) == ("2027-01-01", "2028-12-31")
    assert (row["latest_end_date"], row["extension"]) == ("2030-12-31", "Two years more")
    assert (row["signed_on"], row["status"]) == ("2026-12-01", "active")
    assert row["contract_title"] == "School cleaning contract"
    assert (row["bids_received"], row["other_bidders"]) == (4, ["Second Place Ltd"])
    assert row["direct_award_reason"] == "Only one could do it"
    assert row["framework_ocids"] == ["ocds-h6vhtk-0000ff"]
    assert (row["location"], row["category"]) == ("London", "services")
    assert row["organization"] == "Leeds City Council"
    assert result.data["top_buyers"] == [{"name": "Leeds City Council", "count": 2}]
    assert result.data["top_suppliers"][0]["count"] == 1
    item = result.primitives[0]
    assert (item.kind, item.recipient_name, item.amount) == ("award", "Brightwell Ltd", 200000)
    assert item.end_date.date().isoformat() == "2028-12-31"


@pytest.mark.asyncio
async def test_a_long_supplier_list_is_cut_after_the_one_asked_for(settings: Settings) -> None:
    result = await _ask(settings, AWARDS, supplier="brightwell limited", query="shampoo")
    row = result.data["records"][0]
    assert (len(row["suppliers"]), row["supplier_count"]) == (10, 12)
    assert row["suppliers"][0]["name"] == "BRIGHTWELL PLC"
    assert "first 10" in row["suppliers_label"]
    assert result.primitives[0].recipient_name.endswith("and 9 more")


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        ({}, ["School cleaning", "Lift repair", "Carpet shampoo"]),
        ({"supplier": "1234567"}, ["School cleaning"]),
        ({"supplier": "10"}, ["Carpet shampoo"]),
        ({"supplier": "Bright well"}, ["School cleaning", "Carpet shampoo"]),
        ({"buyer": "MoD"}, ["Lift repair"]),
        ({"sort": "ending_first"}, ["Carpet shampoo", "School cleaning", "Lift repair"]),
        ({"sort": "largest"}, ["Carpet shampoo", "Lift repair", "School cleaning"]),
        ({"ends_after": "2028-01-01"}, ["School cleaning"]),
        ({"ends_before": "2027-06-30"}, ["Carpet shampoo"]),
    ],
)
@pytest.mark.asyncio
async def test_award_filters(settings: Settings, options: Json, expected: list[str]) -> None:
    assert _titles(await _ask(settings, AWARDS, **options)) == expected


@pytest.mark.asyncio
async def test_a_winner_that_may_be_a_person_is_labelled(settings: Settings) -> None:
    row = (await _ask(settings, AWARDS, query="lift")).data["records"][0]
    assert "one person" in row["suppliers"][0]["label"]
    assert "end_date" not in row


@pytest.mark.asyncio
async def test_an_empty_answer_says_why(settings: Settings) -> None:
    result = await _ask(settings, TENDERS, buyer="Leds City Council")
    assert result.data["records"] == []
    assert "It does not mean there is none" in _notes(result)
    assert "No buyer in the window is named Leds City Council" in _notes(result)
    assert "Close ones: Leeds City Council" in _notes(result)
    result = await _ask(settings, AWARDS, supplier="Brightwell", query="bridges")
    assert "The window has notices for supplier Brightwell, but none that fit" in _notes(result)
    past = await _ask(settings, AWARDS, offset=50)
    assert "offset is past the last of 3 matches" in _notes(past)


@pytest.mark.asyncio
async def test_results_come_in_pages(settings: Settings) -> None:
    result = await _ask(settings, AWARDS, limit=2)
    assert (result.page.total, result.page.next_cursor) == (3, "2")
    last = await _ask(settings, AWARDS, limit=2, offset=2)
    assert (last.data["count"], last.page.next_cursor) == (1, None)


@pytest.mark.asyncio
async def test_a_notice_shows_everything_and_what_came_later(settings: Settings) -> None:
    site = Site()
    page = "https://www.find-tender.service.gov.uk/Notice/000107-2026?origin=SearchResults"
    result = await _ask(settings, GET, site, notice=page, include_release=True)
    assert site.paths == [f"{PATH}/000107-2026", f"{PATH}/ocds-h6vhtk-00006b"]
    data = result.data
    assert data["notice"]["title"] == "Bridge painting"
    assert [h["notice"] for h in data["history"]] == ["000108-2026", "000107-2026"]
    assert data["history"][0]["deadline"] == "2026-12-21T12:00:00Z"
    assert data["is_newest_notice"] is False
    assert "000108-2026 is newer" in _notes(result)
    assert data["release"]["id"] == "000107-2026"
    assert len(result.source_urls) == 2


@pytest.mark.asyncio
async def test_a_notice_has_lots_documents_and_awards(settings: Settings) -> None:
    result = await _ask(settings, GET, notice="000100-2026", include_release=True)
    lot = result.data["lots"][0]
    assert (lot["value"], lot["end_date"]) == (60000, "2030-03-31")
    # No limit is written as a number too large to read, and it must not reach JSON.
    assert lot["award_criteria"] == [{"name": "Price", "weights": [60, None]}]
    json.dumps(result.data, allow_nan=False)
    assert result.data["documents"][0]["url"].endswith("/000100-2026")
    assert result.data["notice"]["summary"].endswith("Long text.")
    assert len(result.data["notice"]["summary"]) > 1000
    assert result.data["is_newest_notice"] is True
    site = Site()
    result = await _ask(settings, GET, site, notice="OCDS-H6VHTK-0000C8")
    assert len(site.paths) == 1
    award = result.data["awards"][0]
    assert (award["suppliers"][0]["name"], award["value"]) == ("Brightwell Ltd", 200000)
    assert award["end_date"] == "2028-12-31"
    assert result.data["history"][0]["winners"] == ["Brightwell Ltd"]
    assert "release" not in result.data


def _correction(number: int, when: str, title: str, text: str, **more: Any) -> Json:
    """A correction under the rules before 2025. It has no status."""
    tender = {"documents": [], "status": None, "amendments": [{"description": text}]}
    return _release(number, when, "tenderUpdate", title, tender=tender, **more)


@pytest.mark.asyncio
async def test_a_correction_of_an_unknown_notice_is_not_an_open_tender(settings: Settings) -> None:
    site = Site(
        [
            _correction(1, "2026-12-09T10:00:00Z", "Clinic", "Contract awarded."),
            # Two corrections of one unknown notice.
            _correction(2, "2026-12-08T10:00:00Z", "Clinic walls", "Awarded", ocid="ocds-h6vhtk-2"),
            _correction(3, "2026-12-09T11:00:00Z", "Clinic walls", "Awarded", ocid="ocds-h6vhtk-2"),
            # A correction of an award notice that is in the window.
            _award(4, "2026-12-08T10:00:00Z", "Clinic roof", "Brightwell Ltd", None),
            _correction(
                5, "2026-12-09T10:00:00Z", "Clinic roof", "New value", ocid=f"ocds-h6vhtk-{4:06x}"
            ),
        ]
    )
    for stage in ("open", "all"):
        result = await _ask(settings, TENDERS, site, query="clinic", stage=stage)
        assert _titles(result) == []
        assert "they give no new deadline: 3. Many of them report an award" in _notes(result)
    assert "no new deadline" not in _notes(await _ask(settings, TENDERS, site, query="boats"))


@pytest.mark.parametrize(
    ("status", "awards"),
    [
        ("cancelled", [{"id": "1", "status": "unsuccessful"}]),
        (
            "complete",
            [{"id": "1", "status": "active", "suppliers": [{"id": "x", "name": "A Ltd"}]}],
        ),
    ],
)
@pytest.mark.asyncio
async def test_a_later_award_notice_ends_a_tender(
    settings: Settings, status: str, awards: list[Json]
) -> None:
    dates = {"tenderPeriod": {"endDate": "2027-01-27T15:00:00Z"}}
    first = _release(1, "2026-12-08T10:00:00Z", "tender", "Boat hire", tender=dates)
    end = _release(
        2,
        "2026-12-08T11:00:00Z",
        "award",
        "Boat hire",
        ocid=first["ocid"],
        tender={"status": status},
        awards=awards,
    )
    assert _titles(await _ask(settings, TENDERS, Site([first]))) == ["Boat hire"]
    result = await _ask(settings, TENDERS, Site([first, end]))
    assert _titles(result) == []
    assert "a later notice awarded or cancelled them: 1." in _notes(result)


@pytest.mark.asyncio
async def test_a_cancelled_contract_is_not_a_win(settings: Settings) -> None:
    def award(number: int, when: str, award_id: str, ocid: str = "ocds-h6vhtk-0000aa") -> Json:
        named = {"id": award_id, "relatedLots": [award_id]}
        contract = {"id": award_id, "awardID": award_id}
        return _award(
            number,
            when,
            "Boats",
            f"Firm {number} Ltd",
            None,
            ocid=ocid,
            award=named,
            contract=contract,
        )

    def stop(number: int, tag: str, ocid: str, **facts: Any) -> Json:
        return _release(number, "2026-12-08T10:00:00Z", tag, "Boats", ocid=ocid, **facts)

    ended = {"id": "1", "awardID": "1"}
    site = Site(
        [
            award(1, "2026-12-07T10:00:00Z", "1"),
            award(2, "2026-12-07T11:00:00Z", "2"),
            stop(
                3,
                "tenderCancellation",
                "ocds-h6vhtk-0000aa",
                awards=[{"id": "1", "status": "active"}],
                contracts=[ended | {"status": "cancelled"}, {"statusDetails": "A sum was wrong"}],
            ),
            # The buyer awards the same contract again.
            award(4, "2026-12-09T10:00:00Z", "1"),
            award(5, "2026-12-07T10:00:00Z", "1", "ocds-h6vhtk-0000bb"),
            stop(
                6,
                "tenderCancellation",
                "ocds-h6vhtk-0000bb",
                awards=[{"id": "1", "status": "cancelled"}],
            ),
            award(7, "2026-12-07T10:00:00Z", "1", "ocds-h6vhtk-0000cc"),
            stop(
                8,
                "contractTermination",
                "ocds-h6vhtk-0000cc",
                contracts=[ended | {"status": "terminated"}],
            ),
        ]
    )
    result = await _ask(settings, AWARDS, site)
    assert [row["upstream_id"] for row in result.data["records"]] == ["000004-2026", "000002-2026"]
    assert "a later notice cancelled or ended them: 3." in _notes(result)
    result = await _ask(settings, AWARDS, site, supplier="Firm 5")
    assert result.data["records"] == []
    assert "a later notice cancelled or ended them: 1." in _notes(result)


def _later(number: int, tag: str, code: str, contract: Json, **more: Any) -> Json:
    """A notice about a contract that was already won."""
    named = {"id": "1", "awardID": "1", "documents": [_doc(f"{number:06d}-2026", code, "Notice")]}
    more |= {"ocid": f"ocds-h6vhtk-{200:06x}", "tender": {"documents": []}}
    return _release(
        number, "2026-12-09T10:00:00Z", tag, "School cleaning", contracts=[named | contract], **more
    )


@pytest.mark.asyncio
async def test_a_change_notice_shows_the_new_value_and_end(settings: Settings) -> None:
    change = {
        "date": "2027-01-15T23:59:59Z",
        "standstill": False,
        "rationale": "More rooms",
        "rationaleClassifications": [{"id": "providedContract"}],
        "period": {"startDate": "2027-01-28T00:00:00Z", "endDate": "2029-06-30T23:59:59Z"},
        "value": {"amountGross": 312, "amount": 260, "currency": "GBP"},
    }
    old = _party("Brightwell Ltd", "S200", "removedSupplier")
    new = _party("Shiny Ltd", "S9", "supplier")
    notice = _later(
        400, "contractAmendment", "UK10", {"proposedAmendments": [change]}, parties=[old, new]
    )
    data = (await _ask(settings, GET, Site([*_releases(), notice]), notice="000400-2026")).data
    assert data["contracts"] == [
        {
            "award_id": "1",
            "changes": [
                {
                    "stage": "planned",
                    "date": "2027-01-15",
                    "reason": "More rooms",
                    "legal_grounds": ["provided contract"],
                    "standstill": False,
                    "value": 260,
                    "value_including_vat": 312,
                    "value_is_with_vat": False,
                    "currency": "GBP",
                    "start_date": "2027-01-28",
                    "end_date": "2029-06-30",
                }
            ],
        }
    ]
    assert [(s["change"], s["name"]) for s in data["supplier_changes"]] == [
        ("removed", "Brightwell Ltd"),
        ("added", "Shiny Ltd"),
    ]
    assert data["history"][0]["contracts"] == [
        {
            "award_id": "1",
            "value": 260,
            "value_is_with_vat": False,
            "currency": "GBP",
            "end_date": "2029-06-30",
        }
    ]
    assert data["history"][1]["winners"] == ["Brightwell Ltd"]
    assert "Each change gives the new value" in " ".join(data["notes"])


@pytest.mark.asyncio
async def test_an_early_end_and_poor_performance_are_shown(settings: Settings) -> None:
    over = {
        "status": "terminated",
        "statusDetails": "Both sides agreed",
        "terminationRationaleClassifications": [{"id": "contractCompleted"}],
        "implementation": {
            "endDate": "2026-08-31T00:00:00+01:00",
            "finalValue": {"amountGross": 108, "amount": 90, "currency": "GBP"},
            "performanceFailures": [{"category": "Breach", "suppliers": [{"name": "A Ltd"}]}],
        },
    }
    site = Site([*_releases(), _later(401, "contractTermination", "UK11", over)])
    data = (await _ask(settings, GET, site, notice="000401-2026")).data
    end = {
        "award_id": "1",
        "status": "terminated",
        "ended_on": "2026-08-31",
        "final_value": 90,
        "final_value_is_with_vat": False,
        "final_currency": "GBP",
        "end_reasons": ["contract completed"],
    }
    assert data["contracts"] == [
        end
        | {
            "status_details": "Both sides agreed",
            "final_value_including_vat": 108,
            "performance_failures": [{"category": "Breach", "suppliers": ["A Ltd"]}],
        }
    ]
    assert data["history"][0]["contracts"] == [end]
    seen = {
        "period": {"startDate": "2026-06-25T00:00:00Z", "endDate": "2026-09-24T23:59:59Z"},
        "measure": "98%",
        "measureClassification": {"id": "met", "description": "Good"},
    }
    kpis = {"implementation": {"metrics": [{"title": "On time", "observations": [seen]}]}}
    site = Site([_later(402, "implementation", "UK9", kpis)])
    data = (await _ask(settings, GET, site, notice="000402-2026")).data
    rating = {"from": "2026-06-25", "to": "2026-09-24", "measured": "98%", "rating": "Good"}
    assert data["contracts"][0]["kpis"] == [{"title": "On time", "ratings": [rating]}]
    assert "contracts" not in data["history"][0]


@pytest.mark.asyncio
async def test_who_may_bid_and_what_the_winner_pays(settings: Settings) -> None:
    place = {"gazetteer": {"identifiers": ["K02000001"]}, "description": None}
    tender = {
        "otherRequirements": {
            "reservedParticipation": ["smeVcse"],
            "reservedParticipationLocation": place,
        },
        "participationFees": [
            {
                "type": ["win"],
                "relativeValue": {"proportion": 0.015, "monetaryValue": "award"},
                "description": "Paid each year",
            }
        ],
    }
    site = Site([_release(1, "2026-12-09T14:00:00Z", "tender", "Road signs", tender=tender)])
    found = (await _ask(settings, TENDERS, site)).data["records"][0]
    shown = (await _ask(settings, GET, site, notice="2026/S 000-000001")).data["notice"]
    for row in (found, shown):
        assert row["reserved_for"] == ["small and medium firms, charities and social enterprises"]
        assert row["reserved_location"] == "United Kingdom"
        assert row["participation_fees"] == [
            {
                "paid_by": "the winner",
                "percent": 1.5,
                "percent_of": "award",
                "description": "Paid each year",
            }
        ]
    place["description"] = "Essex"
    assert (await _ask(settings, TENDERS, site)).data["records"][0]["reserved_location"] == "Essex"


@pytest.mark.parametrize(
    ("region", "code", "found"),
    [
        ("Kent", "UKJ44", True),
        ("kent", "UKJ35", False),
        ("Greater Manchester", "UKD33", True),
        ("West Yorkshire", "UKE45", True),
        ("Greater London", "UKI42", True),
        ("N Ireland", "UKN06", True),
        ("Great Britain", "UKM82", True),
        ("Great Britain", "UKN06", False),
        ("Tyne & Wear", "UKC22", True),
        ("Yorkshire", "UKE45", True),
        ("Midlands", "UKF14", True),
    ],
)
@pytest.mark.asyncio
async def test_everyday_place_names_are_known(
    settings: Settings, region: str, code: str, found: bool
) -> None:
    items = {"items": _items("90910000", "Cleaning services", code)}
    site = Site([_release(1, "2026-12-09T14:00:00Z", "tender", "Road signs", tender=items)])
    result = await _ask(settings, TENDERS, site, region=region)
    assert bool(result.data["total"]) == found
    assert "not a region or county known here" not in _notes(result)


@pytest.mark.asyncio
async def test_a_wider_or_unknown_place_is_explained(settings: Settings) -> None:
    items = {"items": _items("90910000", "Cleaning services", "UKJ")}
    site = Site([_release(1, "2026-12-09T14:00:00Z", "tender", "Road signs", tender=items)])
    result = await _ask(settings, TENDERS, site, region="Kent")
    assert "states no region as narrow as the one asked: 1." in _notes(result)
    # Leeds is the town of the buyer, and Otley is in no table.
    assert _titles(await _ask(settings, TENDERS, site, region="leeds")) == ["Road signs"]
    where = {"description": "West Midlands, Yorkshire and the Humber"}
    items["items"][0]["deliveryLocation"] = where
    assert _titles(await _ask(settings, TENDERS, site, region="West Yorkshire")) == []
    where["description"] = "Halifax, West Yorkshire"
    assert _titles(await _ask(settings, TENDERS, site, region="West Yorkshire")) == ["Road signs"]
    result = await _ask(settings, TENDERS, site, region="Otley")
    assert result.data["total"] == 0
    assert "Otley is not a region or county known here" in _notes(result)


@pytest.mark.parametrize(
    ("value", "stated"), [(0, False), (0.01, False), (1, False), (2, True), (None, False)]
)
@pytest.mark.asyncio
async def test_a_value_of_nothing_is_not_an_amount(
    settings: Settings, value: float | None, stated: bool
) -> None:
    worth = {"value": {"amount": value, "currency": "GBP"}}
    site = Site([_release(1, "2026-12-09T14:00:00Z", "tender", "Road signs", tender=worth)])
    result = await _ask(settings, TENDERS, site, max_value=50_000)
    assert bool(result.data["total"]) == stated
    assert ("states no value: 1." in _notes(result)) != stated


@pytest.mark.asyncio
async def test_a_suggested_date_is_never_after_today(settings: Settings) -> None:
    result = await _ask(settings, TENDERS, closing_within_days=60)
    assert "Set published_to to 2026-12-10 for later" in _notes(result)
    result = await _ask(settings, TENDERS, closing_within_days=69)
    assert "ends 1 day ago" in _notes(result)


@pytest.mark.parametrize(
    "words",
    [
        "cleaning cleaner cleaners cleans",
        "engineer engineers engineering",
        "bus buses",
        "taxi taxis",
        "fence fences fencing",
        "plaster plastering plasterer plasterers",
        "box boxes",
        "branch branches",
        "house houses",
        "case cases",
        "wire wires wiring",
        "tile tiles tiling",
        "cater catering caterers",
        "lorry lorries",
        "drive driver drivers driving",
        "nurse nurses nursing",
    ],
)
def test_forms_of_a_word_are_one_word(words: str) -> None:
    assert len({uk_tenders._stem(word) for word in words.split()}) == 1


def test_other_words_stay_apart() -> None:
    words = "engine engineer care car bus business train tram glass campus water string".split()
    assert len({uk_tenders._stem(word) for word in words}) == len(words)


@pytest.mark.parametrize(
    ("wanted", "name", "same"),
    [
        ("Capita", "Capital and Centric Development", False),
        ("Capita", "CAPITA BUSINESS SERVICES LTD", True),
        ("thameswater", "Thames Water Utilities Limited", True),
        ("British Telecom", "British Telecommunications PLC", True),
        ("365", "RECRUIT 365 LTD", True),
        ("Hackney council", "London Borough of Hackney", True),
        ("Swansea Council", "City & County of Swansea", True),
        ("Swansea Council", "Swansea University", False),
        ("Glasgow council", "City of Glasgow College", False),
        ("Barnsley council", "Barnsley MBC", True),
        ("Leeds City Council", "Leeds City College", False),
        ("Newcastle City Council", "Newcastle-under-Lyme Borough Council", False),
        ("council", "London Borough of Hackney", False),
    ],
)
def test_names_match_however_they_are_typed(wanted: str, name: str, same: bool) -> None:
    assert uk_tenders._same_name(wanted, [name]) == same


@pytest.mark.asyncio
async def test_a_misspelled_council_gets_the_right_hint(settings: Settings) -> None:
    names = ["Knowsley Council", "Chorley Council", "London Borough of Hackney"]
    site = Site(
        [
            _release(n, "2026-12-09T14:00:00Z", "tender", "Signs", _party(name, f"B{n}", "buyer"))
            for n, name in enumerate(names, 1)
        ]
    )
    result = await _ask(settings, TENDERS, site, buyer="Hackny council")
    assert "named Hackny council. Close ones: London Borough of Hackney." in _notes(result)


@pytest.mark.asyncio
async def test_an_unknown_notice_is_not_found(settings: Settings) -> None:
    with pytest.raises(ResourceNotFound, match="999999-2026"):
        await _ask(settings, GET, notice="999999-2026")


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        (TENDERS, {"query": "services"}),
        (TENDERS, {"days": 32}),
        (TENDERS, {"limit": 51}),
        (TENDERS, {"offset": 20_001}),
        (TENDERS, {"min_value": 2e12}),
        (TENDERS, {"closing_within_days": 366}),
        (TENDERS, {"min_value": 5, "max_value": 4}),
        (TENDERS, {"published_to": "2026-12-11"}),
        (TENDERS, {"published_to": "2020-12-31"}),
        (TENDERS, {"cpv": "9"}),
        (AWARDS, {"stage": "open"}),
        (GET, {"notice": "hello world"}),
        (GET, {"notice": "1234567-2026"}),
        (GET, {"notice": "2026/S 000-1234567"}),
    ],
)
@pytest.mark.asyncio
async def test_bad_options_are_refused(settings: Settings, capability: str, options: Json) -> None:
    with pytest.raises(ValidationError):
        await _ask(settings, capability, **options)


@pytest.mark.asyncio
async def test_a_changed_reply_is_an_error(settings: Settings) -> None:
    no_date = _release(1, "2026-12-09T14:00:00Z", "tender", "X") | {"date": None}

    def reply(body: Json) -> Any:
        return lambda _: httpx.Response(200, json=body)

    with pytest.raises(UpstreamError, match="no id, ocid, date or tag"):
        await _ask(settings, TENDERS, reply({"releases": [no_date]}))
    with pytest.raises(UpstreamError, match="no cursor"):
        await _ask(settings, TENDERS, reply({"releases": [], "links": {"next": "https://x/"}}))
    loop = {"releases": [], "links": {"next": "https://x/?cursor=same"}}
    with pytest.raises(UpstreamError, match="did not finish"):
        await _ask(settings, TENDERS, reply(loop))


def test_the_license_and_operations_are_stated(settings: Settings) -> None:
    descriptor = _adapter(settings, Site()).describe()
    assert descriptor.license == "Open Government Licence v3.0"
    assert "Contains public sector information" in str(descriptor.attribution)
    assert [c.id for c in descriptor.capabilities] == [TENDERS, AWARDS, GET]
    assert _adapter(settings, Site()).primitive_capabilities() == {TENDERS, AWARDS, GET}


@pytest.mark.asyncio
async def test_notices_that_cannot_be_read_are_not_an_empty_answer(settings: Settings) -> None:
    bare = {"id": "1", "ocid": "2", "date": "2026-12-09T14:00:00Z", "tag": ["tender"]}
    for capability in (TENDERS, AWARDS):
        for releases in (["notice"], [bare]):
            body = {"releases": releases}
            with pytest.raises(UpstreamError, match="not evidence"):
                await _ask(settings, capability, lambda _, b=body: httpx.Response(200, json=b))
        result = await _ask(settings, capability, Site([]))
        assert result.data["records"] == []
