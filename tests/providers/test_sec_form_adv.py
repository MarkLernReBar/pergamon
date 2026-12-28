"""Investment advisers from the SEC's daily lists and their Form ADV reports."""

from __future__ import annotations

import asyncio
import gzip
import io
from pathlib import Path
from typing import Any

import httpx
import pytest
from conftest import call_adapter
from old_calls import call
from pydantic import ValidationError
from pypdf import PdfWriter
from pypdf.generic import (
    ArrayObject,
    DecodedStreamObject,
    DictionaryObject,
    FloatObject,
    NameObject,
)

from pergamon import form_adv_lists
from pergamon.config import Settings
from pergamon.contracts import AdapterResult
from pergamon.errors import InvalidOptions, ResourceNotFound, UpstreamError, UpstreamRateLimited
from pergamon.form_adv_reports import FUND_TYPES, parse_report
from pergamon.http import HttpGateway
from pergamon.providers.factory import build_adapters
from pergamon.providers.sec_form_adv import HOST, SecFormAdvAdapter
from pergamon.registry import ProviderRegistry

INDEX = {
    "files": [
        {"name": "IA_FIRM_SEC_Feed_12_24_2026.xml.gz"},
        {"name": "IA_FIRM_SEC_Feed_01_02_2026.xml.gz"},
        {"name": "IA_FIRM_STATE_Feed_12_24_2026.xml.gz"},
    ]
}


def firm(crd: int, name: str, assets: int | None, funds: int = 0, **more: str) -> str:
    era = more.get("kind") == "ERA"
    money = f'<Item5F Q5F2A="{assets}" Q5F2C="{assets}" Q5F2F="4"/>' if assets else "<Item5F/>"
    joined = '<Rgstn FirmType="Registered" St="APPROVED" Dt="2020-01-01"/>'
    if era:
        joined = '<Rgstn FirmType="ERA" St="ACTIVE" Dt="2020-01-01"/>'
    if more.get("kind") == "state":
        regulator = '<Rgltr Cd="TX" St="APPROVED" Dt="2021-02-03"/>'
        joined = f"<StateRgstn><Rgltrs>{regulator}</Rgltrs></StateRgstn>"
    return (
        f'<Firm><Info FirmCrdNb="{crd}" SECNb="{802 if era else 801}-{crd}" BusNm="{name}" '
        f'LegalNm="{name}"/>'
        f'<MainAddr Strt1="1 Sample St" City="{more.get("city", "AUSTIN")}" State="TX" '
        'Cntry="United States" PostlCd="78701" PhNb="512-555-0100"/>'
        f'{joined}<Filing Dt="2026-03-30"/>'
        "<FormInfo><Part1A><Item1><WebAddrs>"
        "<WebAddr>https://www.linkedin.com/company/acme</WebAddr>"
        f"<WebAddr>https://{crd}.example</WebAddr></WebAddrs></Item1>"
        '<Item3A OrgFormNm="Limited Liability Company"/>'
        f'<Item5A TtlEmp="12"/><Item5D Q5DF1="2" Q5DF3="{funds}"/>{money}'
        '<Item7B Q7B="Y"/></Part1A></FormInfo></Firm>'
    )


FIRMS = [
    firm(11, "Acme Capital Partners LLC", 900_000_000, 900_000_000),
    firm(12, "Elm Wealth Inc", 2_000_000_000, 100),
    firm(13, "Oak Ventures LP", None, kind="ERA", city="DALLAS"),
]
STATE_FIRMS = [
    firm(12, "Elm Wealth Inc", 2_000_000_000, 100),
    firm(21, "Birch Planning LLC", 40_000_000, kind="state"),
]


def feed(firms: list[str], root: str = "IAPDFirmSECReport") -> bytes:
    text = (
        f'<?xml version="1.0"?><{root} GenOn="2026-12-24"><Firms>{"".join(firms)}</Firms></{root}>'
    )
    return gzip.compress(text.encode())


def fund(number: int, name: str, chosen: str, assets: str) -> list[str]:
    """The words and buttons of one fund as the form prints them."""
    buttons = []
    for label, kind in FUND_TYPES:
        buttons += ["/On" if kind == chosen else "/Off", label]
    return [
        "Name of the private fund:",
        name,
        "(b)",
        f"805-{number}",
        "Delaware",
        "3.",
        "What type of fund is the private fund?",
        *buttons,
        "Current gross asset value",
        assets,
        "Minimum investment commitment",
        "$ 250,000",
        "Approximate number of the",
        "31",
    ]


def report(pages: list[list[str]], crd: int = 11) -> bytes:
    writer = PdfWriter()
    images = {}
    for name in ("/On", "/Off"):
        image = DecodedStreamObject()
        image.set_data(name.encode())
        image[NameObject("/Subtype")] = NameObject("/Image")
        images[NameObject(name)] = writer._add_object(image)
    for tokens in [[f"CRD Number: {crd}"], *pages]:
        page = writer.add_blank_page(600, 800)
        lines = []
        for at, token in enumerate(tokens):
            escaped = token.replace("(", r"\(").replace(")", r"\)")
            drawn = f"{token} Do" if token in ("/On", "/Off") else f"({escaped}) Tj"
            lines.append(f"10 {790 - at * 10} Td {drawn}")
        # Text outside the window belongs to another page.
        lines.append("10 -50 Td (What type of fund is hidden) Tj")
        form = DecodedStreamObject()
        form.set_data("\n".join(lines).encode())
        form[NameObject("/Subtype")] = NameObject("/Form")
        form[NameObject("/BBox")] = ArrayObject([FloatObject(x) for x in (0, 0, 600, 800)])
        form[NameObject("/Resources")] = DictionaryObject(
            {NameObject("/XObject"): DictionaryObject(images)}
        )
        canvas = DecodedStreamObject()
        canvas.set_data(b"0 0 600 800 re W n 1.0 0.0 0.0 1.0 0 0 cm /Canvas Do")
        page[NameObject("/Contents")] = writer._add_object(canvas)
        page[NameObject("/Resources")] = DictionaryObject(
            {
                NameObject("/XObject"): DictionaryObject(
                    {NameObject("/Canvas"): writer._add_object(form)}
                )
            }
        )
    packed = io.BytesIO()
    writer.write(packed)
    return packed.getvalue()


ACME = report(
    [
        fund(1000001, "Acme Buyout Fund I LP", "private_equity", "$ 800,000,000"),
        fund(1000002, "Acme Venture (II) LP", "venture_capital", "$ 100,000,000"),
    ]
)


async def ask(
    settings: Settings,
    capability: str,
    listed: bytes | None = None,
    paper: bytes = ACME,
    **options: Any,
) -> AdapterResult:
    def answer(request: httpx.Request) -> httpx.Response:
        assert request.url.host == HOST
        if request.url.path.endswith("manifest.json"):
            return httpx.Response(200, json=INDEX)
        if request.url.path.endswith("IA_FIRM_SEC_Feed_12_24_2026.xml.gz"):
            return httpx.Response(200, content=feed(FIRMS) if listed is None else listed)
        if request.url.path.endswith("IA_FIRM_STATE_Feed_12_24_2026.xml.gz"):
            return httpx.Response(200, content=feed(STATE_FIRMS, "IAPDFirmStateReport"))
        if request.url.path == "/reports/ADV/13/PDF/13.pdf":
            return httpx.Response(200, content=report([], crd=13))
        assert request.url.path == "/reports/ADV/11/PDF/11.pdf"
        return httpx.Response(200, content=paper)

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        adapter = SecFormAdvAdapter(settings, http)
        return await call_adapter(adapter, capability, options)
    finally:
        await http.close()


@pytest.fixture(autouse=True)
def few(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(form_adv_lists, "LEAST_ADVISERS", 1)


async def test_advisers_by_assets(settings: Settings) -> None:
    result = await ask(settings, "advisers.search", state="Texas", min_aum=1_000_000_000)
    data: Any = result.data
    (row,) = data["advisers"]
    assert (row["firm_name"], row["aum"]) == ("Elm Wealth Inc", 2_000_000_000)
    assert row["discretionary_aum"] == 2_000_000_000 and row["account_count"] == 4
    assert (row["employees"], row["filing_date"]) == (12, "2026-03-30")
    assert (row["registration_status"], row["firm_type"]) == ("APPROVED", "Registered")
    assert row["sec_registered"] is True and row["advises_private_funds"] is True
    assert (row["sec_number"], row["status_since"]) == ("801-12", "2020-01-01")
    assert row["clients"] == [
        {"type": "private_and_other_pooled_funds", "clients": 2, "assets_usd": 100}
    ]
    assert row["source_url"] == "https://adviserinfo.sec.gov/firm/summary/12"
    # The page on a social network is not the website.
    assert row["website"] == "https://12.example"
    assert data["generated_on"] == "2026-12-24"
    assert (data["firms_indexed"], data["total_matches"]) == (3, 1)
    # The exempt adviser fits the place, and nobody knows whether it fits the range.
    assert data["left_out_without_total"] == 1 and "ERA" in data["note"]
    (found,) = result.primitives
    assert found.identifiers == {"crd_number": "12", "sec_number": "801-12"}
    assert result.source_urls[1].endswith("/IA_FIRM_SEC_Feed_12_24_2026.xml.gz")


@pytest.mark.parametrize(
    ("options", "names"),
    [
        ({}, ["Elm Wealth Inc", "Acme Capital Partners LLC", "Oak Ventures LP"]),
        ({"min_fund_share": 90}, ["Acme Capital Partners LLC"]),
        ({"firm_type": "ERA"}, ["Oak Ventures LP"]),
        ({"city": "Dallas"}, ["Oak Ventures LP"]),
        ({"company_name": "acme capital"}, ["Acme Capital Partners LLC"]),
        # Letters inside a word count only when no name holds the word.
        ({"company_name": "ealth"}, ["Elm Wealth Inc"]),
        ({"company_name": "801-11"}, ["Acme Capital Partners LLC"]),
        ({"crd_number": "13"}, ["Oak Ventures LP"]),
        ({"max_aum": 900_000_000}, ["Acme Capital Partners LLC"]),
        ({"sort": "assets_ascending", "limit": 1}, ["Acme Capital Partners LLC"]),
        ({"offset": 2}, ["Oak Ventures LP"]),
        ({"fund_type": "private_equity"}, ["Acme Capital Partners LLC"]),
        ({"fund_type": "hedge"}, []),
        ({"registry": "state"}, ["Elm Wealth Inc", "Birch Planning LLC"]),
        # A name or number that the first list lacks is looked up in the other.
        ({"company_name": "Birch Planning"}, ["Birch Planning LLC"]),
        ({"crd_number": "21"}, ["Birch Planning LLC"]),
        ({"company_name": "Birch Planning", "registry": "sec"}, []),
    ],
)
async def test_filters(settings: Settings, options: dict[str, Any], names: list[str]) -> None:
    data: Any = (await ask(settings, "advisers.search", **options)).data
    assert [row["firm_name"] for row in data["advisers"]] == names


async def test_a_state_adviser_is_not_registered_with_the_sec(settings: Settings) -> None:
    data: Any = (await ask(settings, "advisers.search", crd_number="21")).data
    (row,) = data["advisers"]
    assert data["lists_searched"] == ["sec", "state"]
    assert row["sec_registered"] is False and row["registration_status"] is None
    assert row["state_registrations"] == ["TX approved"] and row["status_since"] == "2021-02-03"
    first: Any = (await ask(settings, "advisers.search", state="TX")).data
    assert "Set registry to state" in first["note"]


@pytest.mark.parametrize("who", [{"crd_number": "11"}, {"company_name": "Acme Capital"}])
async def test_the_funds_of_one_adviser(settings: Settings, who: dict[str, str]) -> None:
    data: Any = (await ask(settings, "advisers.funds", **who)).data
    assert [
        (row["name"], row["fund_type"], row["gross_assets_usd"], row["owners"])
        for row in data["funds"]
    ] == [
        ("Acme Buyout Fund I LP", "private_equity", 800_000_000, 31),
        ("Acme Venture (II) LP", "venture_capital", 100_000_000, 31),
    ]


async def test_an_unknown_adviser_is_not_an_empty_answer(settings: Settings) -> None:
    with pytest.raises(ResourceNotFound):
        await ask(settings, "advisers.funds", company_name="Nobody Example")
    with pytest.raises(InvalidOptions):
        await ask(settings, "advisers.search", city="Nowhere")


@pytest.mark.parametrize(
    "listed",
    [
        b"<html>Sorry</html>",
        gzip.compress(b"<html>Sorry</html>"),
        feed([]),
        feed(FIRMS, "IAPDFirmStateReport"),
        feed(FIRMS)[:200],
        gzip.compress(
            b'<!DOCTYPE x [<!ENTITY a SYSTEM "file:///etc/hostname">]>'
            b'<IAPDFirmSECReport GenOn="2026-12-24"><Firms><Firm>'
            b'<Info FirmCrdNb="1" BusNm="&a;"/></Firm></Firms></IAPDFirmSECReport>'
        ),
        # Half of the entries hold no name.
        feed([*FIRMS, *["<Firm><Info/></Firm>"] * 3]),
        feed([*FIRMS, firm(14, "Fir Advisers", 1).replace('Q5F2C="1"', 'Q5F2C="n/a"')]),
    ],
)
async def test_another_list_is_an_error(settings: Settings, listed: bytes) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, "advisers.search", listed)


@pytest.mark.parametrize(
    "paper",
    [
        b"<html>Sorry</html>",
        report([], crd=99),
        # The size of the fund is missing.
        report([fund(1000001, "Acme Fund", "hedge", "$ 1")[:-6]]),
    ],
)
async def test_another_report_is_an_error(settings: Settings, paper: bytes) -> None:
    with pytest.raises(UpstreamError):
        await ask(settings, "advisers.funds", paper=paper, crd_number="11")


def test_two_marked_buttons_leave_the_type_open() -> None:
    tokens = fund(1000001, "Acme Fund", "hedge", "$ 1")
    tokens[tokens.index("/Off")] = "/On"
    (found,) = parse_report(report([tokens])).funds
    assert found.fund_type is None


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("advisers.search", {"min_aum": 5, "max_aum": 1}),
        ("advisers.search", {"state": "ZZ"}),
        ("advisers.search", {"firm_type": "ERA", "min_fund_share": 5}),
        ("advisers.funds", {}),
        ("advisers.funds", {"company_name": "Acme", "crd_number": "11"}),
    ],
)
async def test_unclear_questions_are_refused(
    settings: Settings, capability: str, options: dict[str, Any]
) -> None:
    with pytest.raises(ValidationError):
        await ask(settings, capability, **options)


async def _private_equity(settings: Settings, refused: int | None = None) -> tuple[Any, list[int]]:
    """Fourteen fund managers, of which each second one runs buyout funds."""
    firms = [firm(n, f"Sample Capital {n}", n * 10**8, n * 10**8) for n in range(20, 34)]
    opened: list[int] = []

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("manifest.json"):
            return httpx.Response(200, json=INDEX)
        if request.url.path.endswith(".xml.gz"):
            return httpx.Response(200, content=feed(firms))
        number = int(request.url.path.rsplit("/", 1)[1].removesuffix(".pdf"))
        opened.append(number)
        if number == refused:
            return httpx.Response(403, text="Your request was refused")
        kind = "private_equity" if number % 2 else "hedge"
        one = fund(1000000 + number, f"Sample Fund {number}", kind, "$ 5,000,000")
        return httpx.Response(200, content=report([one], crd=number))

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    try:
        adapter = SecFormAdvAdapter(settings, http)
        options = {"fund_type": "private_equity", "limit": 50}
        return (await call_adapter(adapter, "advisers.search", options)).data, opened
    finally:
        await http.close()


async def test_a_whole_list_takes_one_call_and_each_report_is_read_once(
    settings: Settings, tmp_path: Path
) -> None:
    kept = settings.model_copy(update={"lakehouse_dir": tmp_path})
    data, opened = await _private_equity(kept)
    names = [f"Sample Capital {n}" for n in range(33, 20, -2)]
    assert [row["firm_name"] for row in data["advisers"]] == names
    assert sorted(opened) == list(range(20, 34)) and data["candidates_not_opened_yet"] == 0

    again, opened = await _private_equity(kept)  # As after a restart.
    assert again["advisers"] == data["advisers"] and opened == []


async def test_a_refused_report_stops_the_others(settings: Settings) -> None:
    data, opened = await _private_equity(settings, refused=28)
    # Reports are opened four at a time, so none after the group with 28 is asked for.
    assert min(opened) == 26 and [row["crd_number"] for row in data["advisers"]] == [
        "33",
        "31",
        "29",
    ]
    assert "stopped" in data and data["candidates_not_opened_yet"] == 9


async def test_a_rate_block_stops_the_next_request_too(settings: Settings) -> None:
    asked: list[str] = []

    def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        return httpx.Response(403, text="<h1>Request Rate Threshold Exceeded</h1>")

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        for _ in range(2):
            with pytest.raises(UpstreamRateLimited, match="Request Rate Threshold Exceeded"):
                await call_adapter(adapter, "advisers.search", {"company_name": "Acme"})
    finally:
        await http.close()
    assert len(asked) == 1


async def test_callers_share_one_read_and_one_may_give_up(settings: Settings) -> None:
    started, release = asyncio.Event(), asyncio.Event()
    asked: list[str] = []

    async def answer(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if request.url.path.endswith("manifest.json"):
            return httpx.Response(200, json=INDEX)
        started.set()
        await release.wait()
        return httpx.Response(200, content=feed(FIRMS))

    http = HttpGateway(settings, transport=httpx.MockTransport(answer), resolve_dns=False)
    adapter = SecFormAdvAdapter(settings, http)
    try:
        first = asyncio.create_task(call_adapter(adapter, "advisers.search", {"state": "TX"}))
        await started.wait()
        first.cancel()
        with pytest.raises(asyncio.CancelledError):
            await first
        release.set()
        found = await asyncio.gather(
            *(call_adapter(adapter, "advisers.search", {"crd_number": n}) for n in ("11", "12"))
        )
    finally:
        await http.close()
    assert [one.data["total_matches"] for one in found] == [1, 1] and len(asked) == 2


def publisher(request: httpx.Request) -> httpx.Response:
    name = request.url.path.rsplit("/", 1)[-1]
    if name.endswith("manifest.json"):
        return httpx.Response(200, json=INDEX)
    if name.startswith("IA_FIRM_SEC"):
        return httpx.Response(200, content=feed(FIRMS))
    if name.startswith("IA_FIRM_STATE"):
        return httpx.Response(200, content=feed(STATE_FIRMS, "IAPDFirmStateReport"))
    assert name == "11.pdf"
    return httpx.Response(200, content=ACME)


async def test_pin_an_exempt_adviser_with_an_asset_range_is_answered(settings: Settings) -> None:
    result = await ask(settings, "advisers.search", firm_type="ERA", min_aum=5)
    data: Any = result.data
    assert data["advisers"] == [] and data["left_out_without_total"] == 1
    assert "ERA" in data["note"]


async def test_pin_the_old_adviser_operations(settings: Settings) -> None:
    found = await call(settings, publisher, "iapd:advisers.search", min_assets=1_000_000_000)
    (row,) = found.data["advisers"]
    assert (row["name"], row["assets_managed_usd"]) == ("Elm Wealth Inc", 2_000_000_000)
    assert (row["status"], row["filed_on"]) == ("registered", "2026-03-30")
    assert found.data["advisers_found"] == 1 and found.data["register"] == "sec"
    assert not any("aum" in note for note in found.data["notes"])
    (item,) = found.primitives
    assert item.provider == "iapd" and item.id == "iapd:12"
    funds = await call(settings, publisher, "iapd:advisers.funds", crd_number="11")
    assert [row["name"] for row in funds.data["funds"]] == [
        "Acme Buyout Fund I LP",
        "Acme Venture (II) LP",
    ]
    # The operations of the same provider that never moved are still there.
    listed = ProviderRegistry(build_adapters(settings, HttpGateway(settings)))
    assert "firms.search" in {one.id for one in listed.get("iapd").describe().capabilities}
