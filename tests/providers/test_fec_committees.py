from __future__ import annotations

import io
import zipfile
from collections.abc import Callable

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.cache import MemoryCache
from pergamon.contracts import ExecuteRequest
from pergamon.errors import UnsafeUpstreamURL, UpstreamError, UpstreamRejected
from pergamon.gateway import Gateway
from pergamon.http import HttpGateway
from pergamon.providers.fec_committees import (
    FEC_DOWNLOAD_HOST,
    CommitteeTotalsOptions,
    FECCommitteesAdapter,
    build_adapters,
)
from pergamon.registry import ProviderRegistry

BUCKET_URL = f"https://{FEC_DOWNLOAD_HOST}/bulk-downloads/2024/webk24.zip"
FEC_URL = "https://www.fec.gov/files/bulk-downloads/2024/webk24.zip"


def line(
    committee_id: str,
    name: str,
    committee_type: str = "Q",
    designation: str = "U",
    frequency: str = "M",
    amounts: dict[int, str] | None = None,
    end: str = "12/31/2024",
    blank: bool = False,
) -> str:
    values = [""] * 21 if blank else ["0"] * 21
    for index, value in (amounts or {}).items():
        values[index] = value
    coverage = "" if blank else end
    return "|".join([committee_id, name, committee_type, designation, frequency, *values, coverage])


# Index 0 is total receipts, 7 total disbursements, 14 cash close of period.
SAMPLE_LINES = [
    line(
        "C99999001",
        "EXAMPLE WIDGET WORKERS PAC",
        amounts={0: "1000.50", 7: "250.25", 14: "750.25", 8: "-12.10", 1: ".7"},
        end="06/30/2024",
    ),
    line("C99999002", "SAMPLE ROOFERS POLITICAL FUND", "N", amounts={0: "0", 7: "0"}),
    line("C99999003", "SAMPLE ROOFERS POLITICAL ACTION COMMITTEE", "O"),
    line("C99999004", "EXAMPLE QUIET PAC", "N", blank=True),
    line("C99999005", "EXAMPLE PARTY OF NOWHERE  FEDERAL", "Y", "U", "Q", {0: "5"}),
    line("C99999006", "DUPLICATE NAME PAC", "Q"),
    line("C99999007", "DUPLICATE NAME PAC", "Q", amounts={0: "9"}),
    line("C99999008", "OTHER THING INC", "I", "U", "", blank=True),
    line("C99999009", "OTHER THING INC PAC", "N"),
    line("C99999010", "ZETA INDEPENDENT GROUP", "I", "U", "", blank=True),
    line("C99999011", "EXAMPLE FOR CONGRESS", "H", "P"),
]


def archive(
    lines: list[str] | None = None, member: str = "webk24.txt", raw: bytes | None = None
) -> bytes:
    body = raw if raw is not None else ("\n".join(lines or SAMPLE_LINES) + "\n").encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as handle:
        handle.writestr(member, body)
    return buffer.getvalue()


def serving(
    payload: bytes, requests: list[httpx.Request] | None = None
) -> Callable[[httpx.Request], httpx.Response]:
    def handler(request: httpx.Request) -> httpx.Response:
        if requests is not None:
            requests.append(request)
        if request.url.host == "www.fec.gov":
            relative = request.url.path.removeprefix("/files")
            return httpx.Response(302, headers={"location": f"https://{FEC_DOWNLOAD_HOST}{relative}"})
        return httpx.Response(200, content=payload, headers={"content-type": "application/zip"})

    return handler


def adapter(settings, handler) -> FECCommitteesAdapter:
    http = HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)
    return FECCommitteesAdapter(http)


async def test_lookup_by_id_preserves_amounts_and_dates(settings) -> None:
    requests: list[httpx.Request] = []
    result = await call_adapter(
        adapter(settings, serving(archive(), requests)),
        "totals.search",
        {"committee_id": "C99999001"},
    )

    data = result.data
    assert [str(request.url) for request in requests] == [FEC_URL, BUCKET_URL]
    assert all(request.method == "GET" for request in requests)
    assert result.source_urls == [BUCKET_URL]
    assert result.primitives[0].url == FEC_URL
    assert data["lookup"] == {
        "by": "committee_id",
        "committee_id": "C99999001",
        "match_basis": "committee_id",
        "status": "found",
    }
    assert data["cycle"] == 2024 and data["cycle_label"] == "2023-2024"
    committee = data["committees"][0]
    assert committee["committee_id"] == "C99999001"
    assert committee["name"] == "EXAMPLE WIDGET WORKERS PAC"
    assert committee["committee_type_label"] == "PAC - qualified"
    assert committee["designation_label"] == "Unauthorized"
    assert committee["filing_frequency_label"] == "Monthly filer"
    assert committee["coverage_end_date"] == "2024-06-30"
    assert committee["totals_reported"] is True
    totals = committee["totals"]
    assert totals["total_receipts"] == "1000.50"
    assert totals["total_disbursements"] == "250.25"
    assert totals["cash_close_of_period"] == "750.25"
    assert totals["transfers_to_affiliates"] == "-12.10"
    assert totals["transfers_from_affiliates"] == "0.7"
    assert totals["debts_owed_by"] == "0"
    assert data["source"]["rows_in_file"] == len(SAMPLE_LINES)
    assert data["source"]["rows_in_scope"] == 8
    assert data["source"]["resolved_url"] == BUCKET_URL
    assert "no individuals" in data["scope"]
    assert result.page is not None and result.page.total == 1


async def test_lowercase_id_is_accepted_and_missing_values_stay_null(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"committee_id": " c99999004 "}
    )

    committee = result.data["committees"][0]
    assert committee["committee_id"] == "C99999004"
    assert committee["totals_reported"] is False
    assert committee["coverage_end_date"] is None
    assert set(committee["totals"].values()) == {None}


async def test_out_of_scope_type_returns_no_identity(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"committee_id": "C99999008"}
    )

    assert result.data["committees"] == []
    assert result.data["lookup"]["status"] == "out_of_scope"
    assert result.data["lookup"]["committee_type"] == "I"
    assert "OTHER THING" not in str(result.data["lookup"])
    assert result.primitives == []


async def test_id_absent_from_cycle_is_honest_absence(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"committee_id": "C99999999"}
    )

    assert result.data["lookup"]["status"] == "not_found"
    assert "2024 cycle" in result.data["lookup"]["reason"]
    assert result.data["count"] == 0
    assert result.page is not None and result.page.total == 0


async def test_name_exact_match_resolves_despite_longer_names(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())),
        "totals.search",
        {"name": "other thing inc pac"},
    )
    assert result.data["lookup"]["status"] == "found"
    assert result.data["lookup"]["match_basis"] == "exact_name"
    assert result.data["committees"][0]["committee_id"] == "C99999009"

    # Punctuation and spacing differences do not matter; the exact tier wins over word matches.
    result = await call_adapter(
        adapter(settings, serving(archive())),
        "totals.search",
        {"name": "Example Party of Nowhere, Federal"},
    )
    assert result.data["committees"][0]["committee_id"] == "C99999005"


async def test_name_with_all_words_in_one_committee_resolves(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "widget workers"}
    )

    lookup = result.data["lookup"]
    assert lookup["status"] == "found"
    assert lookup["match_basis"] == "all_words_in_name"
    assert result.data["committees"][0]["totals"]["total_receipts"] == "1000.50"
    assert result.primitives[0].identifiers == {"fec_committee_id": "C99999001"}


async def test_ambiguous_name_lists_identity_without_totals(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "sample roofers"}
    )

    assert result.data["lookup"]["status"] == "ambiguous"
    assert result.data["total_matches"] == 2
    assert [c["committee_id"] for c in result.data["committees"]] == ["C99999002", "C99999003"]
    assert all("totals" not in c for c in result.data["committees"])
    assert all("total_receipts" not in p.attributes for p in result.primitives)

    duplicate = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "Duplicate Name PAC"}
    )
    assert duplicate.data["lookup"]["status"] == "ambiguous"
    assert duplicate.data["lookup"]["match_basis"] == "exact_name"
    assert duplicate.data["count"] == 2

    limited = await call_adapter(
        adapter(settings, serving(archive())),
        "totals.search",
        {"name": "sample roofers", "limit": 1},
    )
    assert limited.data["count"] == 1
    assert limited.data["total_matches"] == 2


async def test_name_matching_only_out_of_scope_types_reports_them(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "zeta independent group"}
    )

    assert result.data["lookup"]["status"] == "not_found"
    assert result.data["lookup"]["out_of_scope_matches"] == 1
    assert result.data["committees"] == []

    mixed = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "other thing inc"}
    )
    assert mixed.data["lookup"]["status"] == "found"
    assert mixed.data["committees"][0]["committee_id"] == "C99999009"
    assert mixed.data["lookup"]["out_of_scope_matches"] == 1
    assert "not returned" in mixed.data["lookup"]["note"]


async def test_name_with_no_match_is_not_found(settings) -> None:
    result = await call_adapter(
        adapter(settings, serving(archive())), "totals.search", {"name": "nothing like this"}
    )

    assert result.data["lookup"]["status"] == "not_found"
    assert result.data["lookup"]["match_basis"] is None
    assert result.primitives == []


async def test_cycle_selects_file_and_direct_reads_reach_the_source(settings) -> None:
    requests: list[httpx.Request] = []
    source = adapter(settings, serving(archive(), requests))
    await call_adapter(source, "totals.search", {"committee_id": "C99999001"})
    await call_adapter(source, "totals.search", {"name": "widget workers"})
    assert [str(r.url) for r in requests] == [FEC_URL, BUCKET_URL] * 2

    requests.clear()
    other = adapter(settings, serving(archive(member="webk22.txt"), requests))
    result = await call_adapter(
        other, "totals.search", {"committee_id": "C99999001", "cycle": 2022}
    )
    assert requests[0].url.path == "/files/bulk-downloads/2022/webk22.zip"
    assert result.data["cycle_label"] == "2021-2022"
    published = "https://www.fec.gov/files/bulk-downloads/2022/webk22.zip"
    assert result.data["source"]["download_url"] == published
    assert result.source_urls == [f"https://{FEC_DOWNLOAD_HOST}/bulk-downloads/2022/webk22.zip"]


async def test_primitive_and_gateway_cache_round_trip(settings) -> None:
    requests: list[httpx.Request] = []
    http = HttpGateway(
        settings, transport=httpx.MockTransport(serving(archive(), requests)), resolve_dns=False
    )
    gateway = Gateway(
        settings=settings,
        registry=ProviderRegistry([FECCommitteesAdapter(http)]),
        http=http,
        cache=MemoryCache(),
    )
    request = ExecuteRequest(
        provider="fec-committees",
        capability="totals.search",
        options={"committee_id": "C99999001"},
    )
    first = await gateway.execute(request, request_id="one")
    second = await gateway.execute(request, request_id="two")
    assert len(requests) == 2
    fresh = await gateway.execute(
        request.model_copy(update={"cache_ttl_seconds": 0}), request_id="fresh"
    )
    await http.close()

    assert len(requests) == 4  # the fresh request must reach the publisher again
    assert fresh.provenance.cache_hit is False
    assert first.provenance.cache_hit is False and second.provenance.cache_hit is True
    assert first.provenance.source_urls == [BUCKET_URL]
    assert first.primitives[0].url == FEC_URL
    assert "Federal Election Commission" in (first.provenance.attribution or "")
    assert "contributors" in (first.provenance.license or "")
    assert second.data == first.data
    primitive = first.primitives[0]
    assert primitive.kind == "organization"
    assert primitive.id == "fec-committees:2024:C99999001"
    assert primitive.attributes["total_receipts"] == "1000.50"
    assert primitive.attributes["coverage_end_date"] == "2024-06-30"


@pytest.mark.parametrize(
    "options",
    [
        {},
        {"committee_id": "C99999001", "name": "widget workers"},
        {"committee_id": "C9999900"},
        {"committee_id": "X99999001"},
        {"name": "ab"},
        {"name": "!!!"},
        {"name": "widget workers", "cycle": 2018},
        {"name": "widget workers", "cycle": 2025},
        {"name": "widget workers", "limit": 0},
        {"name": "widget workers", "limit": 26},
        {"name": "widget workers", "url": "https://example.com"},
    ],
)
def test_invalid_options_are_rejected(options: dict[str, object]) -> None:
    with pytest.raises(ValidationError):
        CommitteeTotalsOptions.model_validate(options)


def test_descriptor_declares_one_capability(settings) -> None:
    http = HttpGateway(
        settings,
        transport=httpx.MockTransport(lambda request: httpx.Response(500)),
        resolve_dns=False,
    )
    adapters = build_adapters(http)
    assert len(adapters) == 1
    descriptor = adapters[0].descriptor
    assert descriptor.id == "fec-committees"
    assert [capability.id for capability in descriptor.capabilities] == ["totals.search"]
    assert adapters[0].primitive_capabilities() == {"totals.search"}


async def test_upstream_not_found_is_not_masked(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, content=b"missing")

    with pytest.raises(UpstreamRejected) as error:
        await call_adapter(
            adapter(settings, handler), "totals.search", {"committee_id": "C99999001"}
        )
    assert error.value.upstream_status == 404


async def test_upstream_server_error_surfaces(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    with pytest.raises(UpstreamError):
        await call_adapter(
            adapter(settings, handler), "totals.search", {"committee_id": "C99999001"}
        )


async def test_redirect_to_unlisted_host_is_refused(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": "https://example.com/webk24.zip"})

    with pytest.raises(UnsafeUpstreamURL):
        await call_adapter(
            adapter(settings, handler), "totals.search", {"committee_id": "C99999001"}
        )


def multi_member() -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as handle:
        handle.writestr("webk24.txt", "x")
        handle.writestr("extra.txt", "y")
    return buffer.getvalue()


def bad_crc() -> bytes:
    payload = bytearray(archive())
    payload[len(payload) // 2] ^= 0xFF
    return bytes(payload)


@pytest.mark.parametrize(
    ("payload", "content_type", "message"),
    [
        (b"<html>not a zip</html>", "application/zip", "not a ZIP archive"),
        (b"<html>not a zip</html>", "text/html", "unexpected content type"),
        (archive(member="other.txt"), "application/zip", "not webk24.txt"),
        (archive(member="../webk24.txt"), "application/zip", "not webk24.txt"),
        (multi_member(), "application/zip", "exactly one"),
        (archive(raw=b""), "application/zip", "size is outside"),
        (archive(raw=b"\xff\xfe"), "application/zip", "not valid UTF-8"),
        (archive(["C99999001|ONLY|Q|U|M"]), "application/zip", "line 1 has 5 fields"),
        (archive([line("C9999900", "SHORT ID")]), "application/zip", "invalid committee ID"),
        (
            archive([line("C99999001", "BAD AMOUNT", amounts={0: "12,5"})]),
            "application/zip",
            "invalid total_receipts amount",
        ),
        (
            archive([line("C99999001", "BAD AMOUNT", amounts={0: "1e5"})]),
            "application/zip",
            "invalid total_receipts amount",
        ),
        (
            archive([line("C99999001", "BAD DATE", end="2024-12-31")]),
            "application/zip",
            "invalid coverage end date",
        ),
        (
            archive([line("C99999001", "BAD DATE", end="13/45/2024")]),
            "application/zip",
            "invalid coverage end date",
        ),
        (
            archive([line("C99999001", "SAME"), line("C99999001", "SAME TOO")]),
            "application/zip",
            "more than once",
        ),
        (
            archive([line("C99999001", "BAD TYPE", "QQ")]),
            "application/zip",
            "invalid committee type",
        ),
        (archive([line("C99999001", "")]), "application/zip", "invalid committee name"),
        (bad_crc(), "application/zip", "archive"),
    ],
    ids=[
        "html-body",
        "html-content-type",
        "wrong-member",
        "path-member",
        "two-members",
        "empty-member",
        "not-utf8",
        "short-record",
        "short-id",
        "amount-comma",
        "amount-exponent",
        "date-iso",
        "date-impossible",
        "duplicate-id",
        "long-type",
        "empty-name",
        "corrupt-archive",
    ],
)
async def test_malformed_download_fails_loudly(
    settings, payload: bytes, content_type: str, message: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "www.fec.gov":
            relative = request.url.path.removeprefix("/files")
            return httpx.Response(302, headers={"location": f"https://{FEC_DOWNLOAD_HOST}{relative}"})
        return httpx.Response(200, content=payload, headers={"content-type": content_type})

    with pytest.raises(UpstreamError, match=message):
        await call_adapter(
            adapter(settings, handler), "totals.search", {"committee_id": "C99999001"}
        )
