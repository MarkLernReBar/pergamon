"""The Coast Guard's vessel service, with made-up vessels."""

from __future__ import annotations

import re
from html import escape
from typing import Any
from xml.etree import ElementTree

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.config import Settings
from pergamon.errors import InvalidOptions, UpstreamError
from pergamon.http import HttpGateway
from pergamon.providers import uscg_vessels as module
from pergamon.providers.uscg_vessels import VesselSearchInput, build_adapters


def vessel(number: int, name: str, **over: str) -> dict[str, str]:
    return {
        "VesselId": str(number),
        "VesselName": name,
        "VesselCallSign": "N/A",
        "ServiceType": "Towing Vessel",
        "ConstructionCompletedYear": "1999",
        "StatusLookupName": "Active",
        "Identification": f"9{number:05d}",
        "CountryLookupName": "UNITED STATES",
        **over,
    }


FLEET = [
    vessel(1, "SUSAN EXAMPLE"),
    vessel(2, "EXAMPLE STAR", ServiceType="Tank Barge", StatusLookupName="Laid Up"),
    vessel(3, "EXAMPLE STAR", OutOfServiceDate="2019-05-12T00:00:00-04:00"),
    vessel(4, "COUNTEREXAMPLES II", ServiceType="Recreational"),
    vessel(5, "EXAMPLE          *", ConstructionCompletedYear="0", ServiceType="Freight Barge"),
    vessel(6, "OAK", Identification="900001A", CountryLookupName="PANAMA"),
    vessel(7, "***"),
]
FORM = (
    '<select name="DropDownListFlag"><option value="ALL">ALL</option>'
    '<option value="1">MARSHALL ISLANDS</option><option value="2">PANAMA</option>'
    '<option value="3">UNITED STATES</option></select>'
)


def reply(rows: list[dict[str, str]]) -> str:
    table = "".join(
        "<VesselSummary>"
        + "".join(f"<{name}>{escape(value)}</{name}>" for name, value in row.items())
        + "</VesselSummary>"
        for row in rows
    )
    inner = f"<NewDataSet>{table}</NewDataSet>" if rows else "<NewDataSet />"
    name = module._OPERATION
    return (
        '<?xml version="1.0" encoding="utf-8"?>'
        '<soap:Envelope xmlns:soap="http://schemas.xmlsoap.org/soap/envelope/"><soap:Body>'
        f'<{name}Response xmlns="https://cgmix.uscg.mil"><{name}Result>{escape(inner)}'
        f"</{name}Result></{name}Response></soap:Body></soap:Envelope>"
    )


class Service:
    """Finds letters anywhere in a name or a number, and whole flags and services, as PSIX does."""

    def __init__(self) -> None:
        self.asked: list[dict[str, str]] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, text=FORM)
        assert request.headers["soapaction"].endswith(f'{module._OPERATION}"')
        body = ElementTree.fromstring(request.content)
        fields = {one.tag.rpartition("}")[2]: one.text or "" for one in body.iter()}
        self.asked.append(fields)
        rows = [
            row
            for row in FLEET
            if fields["VesselName"] in row["VesselName"]
            and fields["VIN"] in row["Identification"]
            and fields["Flag"] in ("", row["CountryLookupName"])
            and fields["Service"] in ("", row["ServiceType"])
        ]
        return httpx.Response(200, text=reply(rows))


async def ask(handler: Any, **options: Any) -> Any:
    settings = Settings(_env_file=None, min_host_interval_seconds=0)
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    (adapter,) = build_adapters(settings, http)
    try:
        return await call_adapter(adapter, "vessels.search", options)
    finally:
        await http.close()


def ids(result: Any) -> list[str]:
    return [row["vessel_id"] for row in result.data["vessels"]]


async def test_a_company_name_gives_candidates_and_says_so() -> None:
    result = await ask(Service(), vessel_name="Example Corp.")
    assert ids(result) == ["5", "3", "2", "1"], "the nearest name and active vessels come first"
    assert result.data["total"] == 4 and result.page.total == 4
    assert result.data["vessels_by_status"] == {"Active": 3, "Laid Up": 1}
    assert "names no owner" in result.data["note"]
    assert "candidate and no proof" in result.data["note"]
    assert "letters or one word: 1." in result.data["note"]
    first, second, *_ = result.data["vessels"]
    assert first["vessel_name"] == "EXAMPLE" and "build_year" not in first
    assert "call_sign" not in first
    assert second["out_of_service_since"] == "2019-05-12"
    item = result.primitives[1]
    assert item.kind == "entity" and item.identifiers["uscg_vessel_id"] == "3"
    assert len({one.id for one in result.primitives}) == 4, "vessels that share a name stay apart"


async def test_pages_and_the_active_filter() -> None:
    page = await ask(Service(), vessel_name="example", active_only=True, limit=2)
    assert ids(page) == ["5", "3"] and page.data["total"] == 3
    assert page.page.next_cursor == "2"
    page = await ask(Service(), vessel_name="example", active_only=True, limit=2, offset=2)
    assert ids(page) == ["1"] and page.page.next_cursor is None


async def test_one_word_stands_for_every_such_service() -> None:
    service = Service()
    result = await ask(service, vessel_name="Example", service="barge")
    assert sorted(ids(result)) == ["2", "5"] and len(service.asked) == 1
    result = await ask(service, build_year=1999, service="Towing")
    assert service.asked[-1]["Service"] == "Towing Vessel"
    assert [row["vessel_name"] for row in result.data["vessels"]][-1] == "SUSAN EXAMPLE"
    with pytest.raises(InvalidOptions, match="Towing Vessel"):
        await ask(service, vessel_name="Example", service="Submarine")


async def test_an_exact_number_comes_alone() -> None:
    assert ids(await ask(Service(), official_number="900001")) == ["1"]
    partial = await ask(Service(), official_number="90000")
    assert partial.data["total"] == 7
    assert partial.data["note"].startswith("No vessel has exactly this number.")
    assert "Not named" in {row["vessel_name"] for row in partial.data["vessels"]}


async def test_an_unknown_flag_is_no_empty_fleet() -> None:
    assert ids(await ask(Service(), vessel_name="Example", flag="US"))[0] == "5"
    assert ids(await ask(Service(), vessel_name="Oak", flag="pana")) == ["6"]
    empty = await ask(Service(), vessel_name="Oak", flag="Marshall Islands")
    assert empty.data["total"] == 0 and empty.data["note"].startswith("No vessel")
    with pytest.raises(InvalidOptions, match="ATLANTIS"):
        await ask(Service(), vessel_name="Oak", flag="Atlantis")


@pytest.mark.parametrize(
    "text",
    [
        "<html>Blocked</html>",
        "no xml at all <",
        reply([]).replace("&lt;NewDataSet /&gt;", ""),
        reply([]).replace("NewDataSet", "Other"),
        reply([{"VesselName": "EXAMPLE"}]),
    ],
)
async def test_a_foreign_reply_is_an_error(text: str) -> None:
    with pytest.raises(UpstreamError):
        await ask(lambda _: httpx.Response(200, text=text), vessel_name="Example")


async def test_a_reply_past_the_size_limit_asks_for_a_narrower_search() -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, headers={"content-length": "99000000"}, content=b"")

    with pytest.raises(InvalidOptions, match="Too many vessels"):
        await ask(handler, vessel_name="Example")


async def test_typed_marks_stay_text() -> None:
    service = Service()
    await ask(service, vessel_name="Example", hin="</HIN><VIN>1")
    assert re.fullmatch(r"</HIN><VIN>1", service.asked[0]["HIN"]) and not service.asked[0]["VIN"]


@pytest.mark.parametrize(
    "options", [{}, {"flag": "UNITED STATES"}, {"build_year": 2020}, {"vessel_name": "**"}]
)
def test_input_validation(options: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        VesselSearchInput(**options)
    assert VesselSearchInput(flag="UNITED STATES", build_year=2020).build_year == 2020


async def test_pin_old_paging_fields_stay() -> None:
    page = await ask(Service(), vessel_name="example", limit=2)
    assert page.data["has_more_pages"] is True and page.data["pages_fetched"] >= 1
    last = await ask(Service(), vessel_name="example", limit=2, offset=2)
    assert last.data["has_more_pages"] is False
