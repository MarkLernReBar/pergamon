from __future__ import annotations

from collections.abc import Callable

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.http import HttpGateway
from pergamon.primitives import Document
from pergamon.providers.washington_bills import WashingtonBillsAdapter

NS = "http://WSLWebServices.leg.wa.gov/"
HEAD = '<?xml version="1.0" encoding="utf-8"?>\n'
LONG = (
    "Improving housing stability for tenants subject to the residential landlord-tenant act "
    "and the manufactured/mobile home landlord-tenant act by limiting rent and fee increases."
)


def tag(name: str, value: str) -> str:
    return f"<{name}>{value}</{name}>"


def version(
    bill_id: str,
    *,
    number: str = "1217",
    biennium: str = "2025-26",
    sub: int = 0,
    eng: int = 0,
    active: bool = False,
    introduced: str = "2025-01-13T00:00:00",
    history: str | None = None,
    action: str = "0001-01-01T00:00:00",
    status: str | None = None,
    companions: str = "<Companions />",
    agency: str = "House",
    request: str | None = None,
    extra: str = "",
) -> str:
    current = [tag("BillId", bill_id)]
    if history is not None:
        current.append(tag("HistoryLine", history))
    current += [
        tag("ActionDate", action),
        "<AmendedByOppositeBody>false</AmendedByOppositeBody>",
        "<PartialVeto>false</PartialVeto>",
        "<Veto>false</Veto>",
        "<AmendmentsExist>false</AmendmentsExist>",
    ]
    if status is not None:
        current.append(tag("Status", status))
    return (
        "<Legislation>"
        + tag("Biennium", biennium)
        + tag("BillId", bill_id)
        + tag("BillNumber", number)
        + tag("SubstituteVersion", str(sub))
        + tag("EngrossedVersion", str(eng))
        + "<ShortLegislationType><ShortLegislationType>B</ShortLegislationType>"
        "<LongLegislationType>Bill</LongLegislationType></ShortLegislationType>"
        + tag("OriginalAgency", agency)
        + tag("Active", "true" if active else "false")
        + "<StateFiscalNote>true</StateFiscalNote><LocalFiscalNote>true</LocalFiscalNote>"
        "<Appropriations>false</Appropriations>"
        + tag("ShortDescription", "Residential tenants")
        + (tag("Request", request) if request else "")
        + tag("IntroducedDate", introduced)
        + "<CurrentStatus>"
        + "".join(current)
        + "</CurrentStatus>"
        + tag("Sponsor", "(Example Member)")
        + tag("PrimeSponsorID", "1")
        + tag("LongDescription", LONG)
        + tag("LegalTitle", "AN ACT Relating to " + LONG)
        + companions
        + extra
        + "</Legislation>"
    )


def array(root: str, *items: str) -> str:
    return f'{HEAD}<{root} xmlns="{NS}">{"".join(items)}</{root}>'


COMPANION = (
    "<Companions><Companion><Biennium>2025-26</Biennium><BillId>SB 5222</BillId>"
    "<Status>SWays &amp; Means</Status></Companion></Companions>"
)
# Observed 2025-26 HB 1217 shape: one engrossed version that carries a session-law status, two
# substitutes, and three rows for the unamended original whose statuses disagree.
HB_1217 = array(
    "ArrayOfLegislation",
    version(
        "EHB 1217",
        eng=1,
        active=True,
        request="H-0385.4",
        history="Effective date 5/7/2025.",
        action="2025-05-07T00:00:00",
        status="C 209 L 25",
        companions=COMPANION,
    ),
    version(
        "SHB 1217",
        sub=1,
        introduced="2025-01-20T00:00:00",
        request="H-0707.1",
        history="1st substitute bill not substituted.",
        action="2025-03-10T00:00:00",
        status="H not subst ",
    ),
    version(
        "2SHB 1217",
        sub=2,
        introduced="2025-02-10T00:00:00",
        request="H-1143.2",
        history="1st substitute bill not substituted.",
        action="2025-03-10T00:00:00",
        status="H not subst ",
    ),
    version("HB 1217", status="H not subst "),
    version("HB 1217", status="H 2nd Reading"),
    version("HB 1217", status="H not subst "),
)
# Observed 2025-26 SB 5222: a proposal that was still in committee, two versions both active.
SB_5222 = array(
    "ArrayOfLegislation",
    version(
        "SB 5222",
        number="5222",
        agency="Senate",
        active=True,
        history="By resolution, reintroduced and retained in present status.",
        action="2026-01-12T00:00:00",
        status="S Ways &amp; Means",
    ),
    version(
        "SSB 5222",
        number="5222",
        agency="Senate",
        sub=1,
        active=True,
        introduced="2025-02-19T00:00:00",
        history="By resolution, reintroduced and retained in present status.",
        action="2026-01-12T00:00:00",
        status="S Ways &amp; Means",
    ),
)


def action(bill_id: str, line: str, day: str, status: str = "C 209 L 25     ") -> str:
    return (
        "<LegislativeStatus>"
        + tag("BillId", bill_id)
        + tag("HistoryLine", line)
        + tag("ActionDate", f"{day}T00:00:00")
        + "<AmendedByOppositeBody>true</AmendedByOppositeBody><PartialVeto>false</PartialVeto>"
        "<Veto>false</Veto><AmendmentsExist>true</AmendmentsExist>"
        + tag("Status", status)
        + "</LegislativeStatus>"
    )


HISTORY = array(
    "ArrayOfLegislativeStatus",
    action("EHB 1217", "Prefiled for introduction.", "2025-01-09"),
    action("EHB 1217", "First reading, referred to Housing.", "2025-01-13"),
    action("EHB 1217", "Effective date 5/7/2025.", "2025-05-07"),
    action("SHB 1217", "HOUS - Executive action taken by committee.", "2025-01-20", "Hnot subst  "),
    action("SHB 1217", "1st substitute bill not substituted.", "2025-03-10", "Hnot subst  "),
)
EMPTY_VERSIONS = array("ArrayOfLegislation")
EMPTY_HISTORY = array("ArrayOfLegislativeStatus")


def xml_response(body: str, status: int = 200) -> httpx.Response:
    return httpx.Response(status, text=body, headers={"content-type": "text/xml; charset=utf-8"})


async def run(
    settings,
    capability: str,
    options: dict[str, object],
    body: str | Callable[[httpx.Request], httpx.Response],
):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return body(request) if callable(body) else xml_response(body)

    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    try:
        result = await call_adapter(WashingtonBillsAdapter(http), capability, options)
    finally:
        await http.close()
    return result, seen


async def test_get_sends_the_documented_request_and_keeps_versions_apart(settings) -> None:
    result, seen = await run(
        settings, "bills.get", {"biennium": "2025-26", "bill_number": 1217}, HB_1217
    )

    (request,) = seen
    assert request.method == "GET"
    assert request.url.host == "wslwebservices.leg.wa.gov"
    assert request.url.path == "/LegislationService.asmx/GetLegislation"
    assert dict(request.url.params) == {"biennium": "2025-26", "billNumber": "1217"}

    data = result.data
    assert [v["bill_id"] for v in data["versions"]] == [
        "EHB 1217",
        "SHB 1217",
        "2SHB 1217",
        "HB 1217",
    ]
    assert data["version_count"] == 4
    assert data["session_years"] == [2025, 2026]
    assert data["active_version_ids"] == ["EHB 1217"]
    ehb = data["versions"][0]
    assert ehb["id"] == "wa-bills:2025-26:EHB-1217"
    assert (ehb["substitute_version"], ehb["engrossed_version"]) == (0, 1)
    assert ehb["status"] == "C 209 L 25"
    assert ehb["status_history_line"] == "Effective date 5/7/2025."
    assert ehb["status_action_date"] == "2025-05-07"
    assert ehb["short_description"] == "Residential tenants"
    assert ehb["description"] == LONG
    assert ehb["introduced_date"] == "2025-01-13"
    assert ehb["state_fiscal_note"] is True and ehb["appropriations"] is False
    assert ehb["companions"] == [
        {"biennium": "2025-26", "bill_id": "SB 5222", "status": "SWays & Means"}
    ]
    assert ehb["url"] == (
        "https://app.leg.wa.gov/billsummary?BillNumber=1217&Year=2025&Initiative=false"
    )
    assert result.source_urls[0].startswith(
        "https://wslwebservices.leg.wa.gov/LegislationService.asmx/GetLegislation?"
    )
    assert len(result.source_urls) == 1
    assert result.data["official_page"] == ehb["url"] == result.primitives[0].url
    assert result.page is not None and result.page.total == 4


async def test_substitute_versions_keep_their_own_dates_and_status(settings) -> None:
    result, _ = await run(
        settings, "bills.get", {"biennium": "2025-26", "bill_number": 1217}, HB_1217
    )

    second = result.data["versions"][2]
    assert second["id"] == "wa-bills:2025-26:2SHB-1217"
    assert second["substitute_version"] == 2
    assert second["introduced_date"] == "2025-02-10"
    assert second["status"] == "H not subst"
    assert second["status_action_date"] == "2025-03-10"
    assert second["active"] is False


async def test_repeated_bill_id_is_one_record_and_a_status_disagreement_is_not_resolved(
    settings,
) -> None:
    result, _ = await run(
        settings, "bills.get", {"biennium": "2025-26", "bill_number": 1217}, HB_1217
    )

    original = result.data["versions"][3]
    assert original["id"] == "wa-bills:2025-26:HB-1217"
    assert original["duplicate_rows"] == 3
    assert original["status"] is None
    assert original["status_action_date"] is None
    assert original["status_conflict"] == [
        {"status": "H 2nd Reading", "history_line": None, "action_date": None},
        {"status": "H not subst", "history_line": None, "action_date": None},
    ]
    # The publisher writes 0001-01-01 for "no date"; that is absence, not a year-1 action.
    assert original["status_history_line"] is None
    assert result.data["versions"][0]["status_conflict"] is None
    assert "no status is reported" in result.data["limitations"]


async def test_a_proposal_is_not_described_as_law_and_people_are_left_out(settings) -> None:
    result, _ = await run(
        settings, "bills.get", {"biennium": "2025-26", "bill_number": 5222}, SB_5222
    )

    senate = result.data["versions"][0]
    assert senate["status"] == "S Ways & Means"
    assert senate["status_history_line"] == (
        "By resolution, reintroduced and retained in present status."
    )
    assert senate["status_action_date"] == "2026-01-12"
    assert senate["original_agency"] == "Senate"
    assert result.data["active_version_ids"] == ["SB 5222", "SSB 5222"]
    assert "is a proposal" in result.data["scope"]
    assert "does not decide whether a bill became law" in result.data["scope"]
    assert not {"enacted", "is_law", "law", "sponsor"} & set(senate)
    assert "Example Member" not in str(result.data)


async def test_each_version_becomes_a_document_with_its_own_identifiers(settings) -> None:
    result, _ = await run(
        settings, "bills.get", {"biennium": "2025-26", "bill_number": 1217}, HB_1217
    )

    assert len(result.primitives) == 4
    document = result.primitives[0]
    assert isinstance(document, Document)
    assert document.id == "wa-bills:2025-26:EHB-1217"
    assert document.document_type == "legislative_bill_version"
    assert document.title == "EHB 1217: Residential tenants"
    assert document.summary == LONG
    assert document.identifiers == {
        "bill_id": "EHB 1217",
        "bill_number": "1217",
        "biennium": "2025-26",
    }
    assert document.attributes["status"] == "C 209 L 25"
    assert len({p.id for p in result.primitives}) == 4


async def test_unknown_bill_number_is_not_found(settings) -> None:
    with pytest.raises(ResourceNotFound, match="9999"):
        await run(
            settings, "bills.get", {"biennium": "2025-26", "bill_number": 9999}, EMPTY_VERSIONS
        )


@pytest.mark.parametrize(
    "options",
    [
        {"biennium": "2024-25", "bill_number": 1217},
        {"biennium": "2025-27", "bill_number": 1217},
        {"biennium": "1989-90", "bill_number": 1217},
        {"biennium": "2025", "bill_number": 1217},
        {"biennium": "2025-26", "bill_number": 0},
        {"biennium": "2025-26", "bill_number": 10000},
        {"biennium": "2025-26", "bill_number": "12x"},
        {"biennium": "2025-26", "bill_number": 1217, "url": "https://example.com/"},
    ],
)
def test_invalid_options_are_rejected_before_any_request(
    settings, options: dict[str, object]
) -> None:
    adapter = WashingtonBillsAdapter(HttpGateway(settings, resolve_dns=False))
    with pytest.raises(ValidationError):
        adapter.capability("bills.get").input_model.model_validate(options)


def test_history_options_are_bounded(settings) -> None:
    adapter = WashingtonBillsAdapter(HttpGateway(settings, resolve_dns=False))
    model = adapter.capability("bills.history").input_model
    base = {"biennium": "2025-26", "bill_number": 1217}
    assert model.model_validate(base).model_dump()["limit"] == 100
    for extra in ({"limit": 0}, {"limit": 501}, {"offset": -1}, {"bill_id": "ehb; drop"}):
        with pytest.raises(ValidationError):
            model.model_validate({**base, **extra})


@pytest.mark.parametrize(
    "body",
    [
        "<ArrayOfLegislation",
        array("ArrayOfLegislativeStatus"),
        array("ArrayOfLegislation", version("EHB 1217", number="1218")),
        array("ArrayOfLegislation", version("EHB 1217", biennium="2023-24")),
        array("ArrayOfLegislation", version("EHB 1218")),
        array("ArrayOfLegislation", version("EHB 1217").replace("true", "yes", 1)),
        array("ArrayOfLegislation", version("EHB 1217", introduced="2025-01-13")),
        array(
            "ArrayOfLegislation",
            version("EHB 1217", status="A"),
            version("EHB 1217", status="A", agency="Senate"),
        ),
        HEAD
        + '<!DOCTYPE x [<!ENTITY a "b">]>'
        + f'<ArrayOfLegislation xmlns="{NS}">&a;</ArrayOfLegislation>',
    ],
)
async def test_a_response_that_does_not_match_the_request_is_an_upstream_error(
    settings, body: str
) -> None:
    with pytest.raises(UpstreamError):
        await run(settings, "bills.get", {"biennium": "2025-26", "bill_number": 1217}, body)


async def test_upstream_failure_is_not_reported_as_missing(settings) -> None:
    with pytest.raises(UpstreamError) as raised:
        await run(
            settings,
            "bills.get",
            {"biennium": "2025-26", "bill_number": 1217},
            lambda request: httpx.Response(503, text="down"),
        )
    assert not isinstance(raised.value, ResourceNotFound)


async def test_history_requests_the_whole_biennium_and_keeps_published_order(settings) -> None:
    result, seen = await run(
        settings, "bills.history", {"biennium": "2025-26", "bill_number": 1217}, HISTORY
    )

    (request,) = seen
    assert request.url.path == ("/LegislationService.asmx/GetLegislativeStatusChangesByBillNumber")
    assert dict(request.url.params) == {
        "biennium": "2025-26",
        "billNumber": "1217",
        "beginDate": "2025-01-01",
        "endDate": "2026-12-31",
    }
    data = result.data
    assert [a["history_line"] for a in data["actions"]][:3] == [
        "Prefiled for introduction.",
        "First reading, referred to Housing.",
        "Effective date 5/7/2025.",
    ]
    assert data["actions"][0] == {
        "id": "wa-bills:2025-26:1217:action:1",
        "sequence": 1,
        "bill_id": "EHB 1217",
        "action_date": "2025-01-09",
        "history_line": "Prefiled for introduction.",
    }
    assert data["total"] == 5 and data["count"] == 5
    assert data["versions_in_feed"] == ["EHB 1217", "SHB 1217"]
    assert data["official_page"].startswith("https://app.leg.wa.gov/billsummary?")
    # The per-row Status repeats the version's present status for every action; it is not kept
    # because it would read as the status on the day of each action.
    assert all("status" not in action for action in data["actions"])
    assert "repeats earlier actions" in data["scope"]
    assert [p.id for p in result.primitives] == [r["id"] for r in data["actions"]]
    assert result.primitives[0].identifiers["bill_id"] == data["actions"][0]["bill_id"]
    assert result.primitives[0].url == data["official_page"]
    assert result.page is not None and result.page.next_cursor is None


async def test_history_pages_and_filters_by_version(settings) -> None:
    first, _ = await run(
        settings,
        "bills.history",
        {"biennium": "2025-26", "bill_number": 1217, "limit": 2},
        HISTORY,
    )
    assert [a["sequence"] for a in first.data["actions"]] == [1, 2]
    assert first.page is not None and first.page.next_cursor == "2" and first.page.total == 5

    second, _ = await run(
        settings,
        "bills.history",
        {"biennium": "2025-26", "bill_number": 1217, "limit": 2, "offset": 4},
        HISTORY,
    )
    assert [a["sequence"] for a in second.data["actions"]] == [5]
    assert second.page is not None and second.page.next_cursor is None

    one_version, _ = await run(
        settings,
        "bills.history",
        {"biennium": "2025-26", "bill_number": 1217, "bill_id": "SHB 1217"},
        HISTORY,
    )
    assert [a["sequence"] for a in one_version.data["actions"]] == [4, 5]
    assert one_version.data["total"] == 2
    assert one_version.data["bill_id_filter"] == "SHB 1217"


async def test_history_with_no_rows_is_not_found(settings) -> None:
    with pytest.raises(ResourceNotFound):
        await run(
            settings,
            "bills.history",
            {"biennium": "2025-26", "bill_number": 9999},
            EMPTY_HISTORY,
        )


@pytest.mark.parametrize(
    "body",
    [
        array("ArrayOfLegislativeStatus", action("EHB 1218", "Prefiled.", "2025-01-09")),
        array("ArrayOfLegislativeStatus", action("EHB 1217", "Prefiled.", "2027-01-09")),
        array("ArrayOfLegislativeStatus", action("EHB 1217", "", "2025-01-09")),
        array("ArrayOfLegislation", version("EHB 1217")),
    ],
)
async def test_history_rows_outside_the_request_are_an_upstream_error(settings, body: str) -> None:
    with pytest.raises(UpstreamError):
        await run(settings, "bills.history", {"biennium": "2025-26", "bill_number": 1217}, body)
