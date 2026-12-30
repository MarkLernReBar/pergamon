from __future__ import annotations

import json

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon import cli
from pergamon.config import Settings
from pergamon.errors import ResourceNotFound, UpstreamError, UpstreamResponseTooLarge
from pergamon.http import HttpGateway
from pergamon.providers.us_reports import (
    CaseGetOptions,
    CaseSearchOptions,
    USReportsAdapter,
    parse_case,
)


def gateway(settings, handler) -> HttpGateway:
    return HttpGateway(settings, transport=httpx.MockTransport(handler), resolve_dns=False)


# Shapes below follow the public files at static.case.law/us/347 (Brown v. Board of Education,
# 347 U.S. 483) and /us/410. Other rows are synthetic cases built on the same shape.
VOLUME_347 = {
    "volume_number": "347",
    "title": None,
    "publisher": "Government Printing Office",
    "publication_year": 1954,
    "start_year": 1953,
    "end_year": 1953,
    "jurisdictions": [{"id": 39, "name": "U.S.", "name_long": "United States"}],
    "redacted": True,
    "nominative_reporter": None,
}


def case_row(
    file_name: str,
    name: str,
    abbreviation: str,
    *,
    volume: int = 347,
    first_page: str | None = None,
    official: str | None = None,
    court: str = "Supreme Court of the United States",
    decision_date: str = "1954-05-17",
) -> dict[str, object]:
    page = first_page or str(int(file_name[:4]))
    return {
        "id": 11301409 + int(file_name[:4]) * 10 + int(file_name[5:]),
        "name": name,
        "name_abbreviation": abbreviation,
        "decision_date": decision_date,
        "docket_number": "NO. 1",
        "first_page": page,
        "last_page": page,
        "citations": [
            {"type": "official", "cite": official or f"{volume} U.S. {page}"},
            {"type": "parallel", "cite": "74 S. Ct. 686"},
        ],
        "court": {"name_abbreviation": "U.S.", "id": 9009, "name": court},
        "jurisdiction": {"id": 39, "name_long": "United States", "name": "U.S."},
        "analysis": {"word_count": 4382, "ocr_confidence": 0.664, "sha256": "ab" * 32},
        "last_updated": "2024-02-27T20:17:26.087665+00:00",
        "provenance": {"date_added": "2019-08-29", "source": "Harvard", "batch": "2018"},
        "file_name": file_name,
    }


BROWN = case_row(
    "0483-01",
    "BROWN et al. v. BOARD OF EDUCATION OF TOPEKA et al.",
    "Brown v. Board of Education",
)
ELLIS = case_row(
    "0926-04",
    "Ellis v. Dixon et al., Members of the Board of Education of the City of Yonkers",
    "Ellis v. Dixon",
    decision_date="1954-03-15",
)
ORDER_A = case_row("0926-01", "Alpha v. Beta", "Alpha v. Beta", decision_date="1954-03-15")
ORDER_B = case_row("0926-02", "Gamma v. Delta", "Gamma v. Delta", decision_date="1954-03-15")
STATE_COURT = case_row(
    "0483-02",
    "Brown v. County",
    "Brown v. County",
    court="Supreme Court of Pennsylvania",
    decision_date="1954-05",
)

BODY = {
    "judges": [],
    "parties": ["BROWN et al. v. BOARD OF EDUCATION OF TOPEKA et al."],
    "attorneys": ["Counsel for the appellants."],
    "corrections": "",
    "head_matter": "BROWN et al. v. BOARD OF EDUCATION OF TOPEKA et al.",
    "opinions": [
        {
            "text": "Mr. Chief Justice Warren\ndelivered the opinion of the Court.\n" + "x" * 500,
            "type": "majority",
            "author": "Mr. Chief Justice Warren",
        }
    ],
}


def router(cases: list[dict[str, object]], seen: list[httpx.Request] | None = None):
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(request)
        assert request.url.host == "static.case.law"
        assert request.method == "GET"
        assert not request.url.params
        if request.url.path == "/us/347/VolumeMetadata.json":
            return httpx.Response(200, json=VOLUME_347)
        if request.url.path == "/us/347/CasesMetadata.json":
            return httpx.Response(200, json=cases)
        if request.url.path == "/us/347/cases/0483-01.json":
            return httpx.Response(200, json={**BROWN, "cites_to": [{}, {}], "casebody": BODY})
        return httpx.Response(404, text="Not Found")

    return handler


def test_readme_compact_call_returns_a_cited_record(monkeypatch, capsys) -> None:
    seen: list[httpx.Request] = []
    handler = router([BROWN], seen)
    monkeypatch.setattr(cli, "HttpGateway", lambda settings: gateway(settings, handler))
    exit_code = cli.main([
        "call", "us-reports", "cases.search", "--options", '{"volume":347,"first_page":483}',
        "--compact",
    ])
    assert exit_code == 0
    result = json.loads(capsys.readouterr().out)
    assert result["status"] == "complete"
    [source] = result["sources"]
    [record] = source["records"]
    assert record["title"] == "Brown v. Board of Education"
    assert record["facts"]["decision_date"] == "1954-05-17"
    assert record["detail"]["options"] == {"volume": 347, "case_file_id": "0483-01"}
    assert len(seen) == 2
    assert source["provenance"]["source_urls"] == [str(req.url) for req in seen]


async def test_search_by_opening_page_returns_the_cited_case(settings) -> None:
    seen: list[httpx.Request] = []
    http = gateway(settings, router([ORDER_A, BROWN, ELLIS], seen))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 483}
    )
    await http.close()

    assert [r.url.path for r in seen] == [
        "/us/347/VolumeMetadata.json",
        "/us/347/CasesMetadata.json",
    ]
    data = result.data
    assert data["count"] == 1 and data["ambiguous"] is False and data["metadata_available"] is True
    case = data["cases"][0]
    assert case["case_file_id"] == "0483-01"
    assert case["name"] == "BROWN et al. v. BOARD OF EDUCATION OF TOPEKA et al."
    assert case["official_citation"] == "347 U.S. 483"
    assert case["official_citation_matches_opening_page"] is True
    assert case["decision_date"] == "1954-05-17" and case["decision_date_precision"] == "day"
    assert case["is_us_supreme_court"] is True and case["same_opening_page_count"] == 1
    assert case["html_url"] == "https://static.case.law/us/347/html/0483-01.html"
    assert case["pdf_url"] == "https://static.case.law/us/347/case-pdfs/0483-01.pdf"
    assert (
        data["volume"]["headnotes_redacted"] is True and data["volume"]["publication_year"] == 1954
    )
    assert result.source_urls == [
        "https://static.case.law/us/347/VolumeMetadata.json",
        "https://static.case.law/us/347/CasesMetadata.json",
    ]
    document = result.primitives[0]
    assert document.identifiers["official_citation"] == "347 U.S. 483"
    assert document.url == case["html_url"]
    assert document.published_at is not None and document.published_at.year == 1954


async def test_search_by_name_matches_words_and_keeps_every_collision(settings) -> None:
    http = gateway(settings, router([BROWN, ELLIS, ORDER_A]))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "name": "board of educ"}
    )
    await http.close()

    assert [c["case_file_id"] for c in result.data["cases"]] == ["0483-01", "0926-04"]
    assert result.data["ambiguous"] is True
    assert result.page is not None and result.page.total == 2
    assert any("Do not assume the first" in note for note in result.data["notes"])


async def test_same_opening_page_cases_are_all_exposed(settings) -> None:
    http = gateway(settings, router([ORDER_A, ORDER_B, ELLIS, BROWN]))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 926}
    )
    await http.close()

    ids = [c["case_file_id"] for c in result.data["cases"]]
    assert ids == ["0926-01", "0926-02", "0926-04"]
    assert {c["same_opening_page_count"] for c in result.data["cases"]} == {3}
    assert result.data["ambiguous"] is True


async def test_other_courts_are_left_out_unless_requested(settings) -> None:
    http = gateway(settings, router([BROWN, STATE_COURT]))
    adapter = USReportsAdapter(http)
    default = await call_adapter(adapter, "cases.search", {"volume": 347, "first_page": 483})
    both = await call_adapter(
        adapter,
        "cases.search",
        {"volume": 347, "first_page": 483, "include_other_courts": True},
    )
    await http.close()

    assert [c["case_file_id"] for c in default.data["cases"]] == ["0483-01"]
    assert default.data["excluded_other_court_cases"] == 1
    assert any("include_other_courts" in note for note in default.data["notes"])
    state = both.data["cases"][1]
    assert state["is_us_supreme_court"] is False
    assert state["court"] == "Supreme Court of Pennsylvania"
    assert state["decision_date_precision"] == "month"
    assert state["same_opening_page_count"] == 2
    assert both.data["ambiguous"] is True


async def test_citation_that_disagrees_with_its_page_is_flagged_not_dropped(settings) -> None:
    odd = case_row("0988-13", "Spencer v. Turner", "Spencer v. Turner", official="347 U.S. 862")
    http = gateway(settings, router([odd]))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 988}
    )
    await http.close()

    case = result.data["cases"][0]
    assert case["official_citation"] == "347 U.S. 862"
    assert case["official_citation_matches_opening_page"] is False


async def test_citation_typo_without_period_still_matches_the_page(settings) -> None:
    typo = case_row("0901-01", "Alpha v. Beta", "Alpha v. Beta", official="347 U.S 901")
    http = gateway(settings, router([typo]))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 901}
    )
    await http.close()

    assert result.data["cases"][0]["official_citation_matches_opening_page"] is True


async def test_absent_opening_page_is_an_honest_empty_result(settings) -> None:
    http = gateway(settings, router([BROWN]))
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 490}
    )
    await http.close()

    assert result.data["cases"] == [] and result.data["total_matching"] == 0
    assert any("pin-cite" in note for note in result.data["notes"])


async def test_search_pages_with_offset_and_cursor(settings) -> None:
    rows = [case_row(f"0926-0{i}", f"Party{i} v. Other", f"Party{i} v. Other") for i in range(1, 6)]
    http = gateway(settings, router(rows))
    adapter = USReportsAdapter(http)
    first = await call_adapter(
        adapter, "cases.search", {"volume": 347, "first_page": 926, "limit": 2}
    )
    second = await call_adapter(
        adapter, "cases.search", {"volume": 347, "first_page": 926, "limit": 2, "offset": 4}
    )
    await http.close()

    assert first.page is not None and first.page.next_cursor == "2" and first.page.total == 5
    assert [c["case_file_id"] for c in second.data["cases"]] == ["0926-05"]
    assert second.page is not None and second.page.next_cursor is None


@pytest.mark.parametrize(
    "options",
    [
        {"volume": 347},
        {"volume": 0, "first_page": 483},
        {"volume": 347, "first_page": 0},
        {"volume": 347, "name": "x"},
        {"volume": 347, "name": "../etc"},
        {"volume": 347, "first_page": 483, "limit": 51},
        {"volume": 347, "first_page": 483, "host": "example.com"},
    ],
)
def test_search_options_reject_unsupported_values(options) -> None:
    with pytest.raises(ValidationError):
        CaseSearchOptions.model_validate(options)


@pytest.mark.parametrize(
    "options",
    [
        {"volume": 347, "case_file_id": "483-01"},
        {"volume": 347, "case_file_id": "0483-01/../x"},
        {"volume": 347, "case_file_id": "0483-01", "excerpt_chars": 20_001},
        {"volume": 347, "case_file_id": "0483-01", "url": "https://example.com"},
    ],
)
def test_get_options_reject_unsupported_values(options) -> None:
    with pytest.raises(ValidationError):
        CaseGetOptions.model_validate(options)


async def test_unknown_volume_is_not_found(settings) -> None:
    http = gateway(settings, lambda request: httpx.Response(404, text="Not Found"))
    with pytest.raises(ResourceNotFound):
        await call_adapter(USReportsAdapter(http), "cases.search", {"volume": 999, "first_page": 1})
    await http.close()


async def test_volume_metadata_for_another_volume_is_rejected(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={**VOLUME_347, "volume_number": "348"})

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError, match="different volume"):
        await call_adapter(
            USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 483}
        )
    await http.close()


async def test_upstream_server_error_is_not_reported_as_missing(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("VolumeMetadata.json"):
            return httpx.Response(200, json=VOLUME_347)
        return httpx.Response(500, text="boom")

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError) as caught:
        await call_adapter(
            USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 483}
        )
    await http.close()
    assert not isinstance(caught.value, ResourceNotFound)


async def test_get_reads_the_case_and_excerpts_each_opinion(settings) -> None:
    seen: list[httpx.Request] = []
    http = gateway(settings, router([BROWN], seen))
    result = await call_adapter(
        USReportsAdapter(http),
        "cases.get",
        {"volume": 347, "case_file_id": "0483-01", "excerpt_chars": 60},
    )
    await http.close()

    assert [r.url.path for r in seen] == [
        "/us/347/VolumeMetadata.json",
        "/us/347/cases/0483-01.json",
    ]
    case = result.data["case"]
    assert case["same_opening_page_count"] is None  # only the individual file was read
    assert case["name"] == "BROWN et al. v. BOARD OF EDUCATION OF TOPEKA et al."
    assert case["official_citation"] == "347 U.S. 483"
    assert case["decision_date"] == "1954-05-17"
    assert case["court"] == "Supreme Court of the United States"
    assert case["cites_to_count"] == 2 and case["source_batch"] == "2018"
    opinion = case["opinions"][0]
    assert opinion["author"] == "Mr. Chief Justice Warren" and opinion["type"] == "majority"
    assert len(opinion["excerpt"]) == 60 and opinion["truncated"] is True
    assert opinion["text_chars"] > 500
    assert result.data["volume"]["headnotes_redacted"] is True
    assert any("headnotes are redacted" in note for note in result.data["notes"])
    assert result.source_urls == [
        "https://static.case.law/us/347/VolumeMetadata.json",
        "https://static.case.law/us/347/cases/0483-01.json",
    ]
    assert result.primitives[0].content == opinion["excerpt"]


async def test_get_without_excerpt_returns_only_lengths(settings) -> None:
    http = gateway(settings, router([BROWN]))
    result = await call_adapter(
        USReportsAdapter(http),
        "cases.get",
        {"volume": 347, "case_file_id": "0483-01", "excerpt_chars": 0},
    )
    await http.close()

    opinion = result.data["case"]["opinions"][0]
    assert opinion["excerpt"] == "" and opinion["text_chars"] > 0
    assert result.primitives[0].content is None


async def test_get_missing_case_file_is_not_found(settings) -> None:
    http = gateway(settings, router([BROWN]))
    with pytest.raises(ResourceNotFound, match="0999-01"):
        await call_adapter(
            USReportsAdapter(http), "cases.get", {"volume": 347, "case_file_id": "0999-01"}
        )
    await http.close()


async def test_get_rejects_a_case_file_that_answers_for_another_case(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("VolumeMetadata.json"):
            return httpx.Response(200, json=VOLUME_347)
        return httpx.Response(200, json={**ELLIS, "casebody": BODY})

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError, match="0926-04"):
        await call_adapter(
            USReportsAdapter(http), "cases.get", {"volume": 347, "case_file_id": "0483-01"}
        )
    await http.close()


async def test_get_flags_a_non_supreme_court_case(settings) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("VolumeMetadata.json"):
            return httpx.Response(200, json=VOLUME_347)
        return httpx.Response(200, json={**STATE_COURT, "casebody": BODY})

    http = gateway(settings, handler)
    result = await call_adapter(
        USReportsAdapter(http), "cases.get", {"volume": 347, "case_file_id": "0483-02"}
    )
    await http.close()

    assert result.data["case"]["is_us_supreme_court"] is False
    assert any("not the US Supreme Court" in note for note in result.data["notes"])


def test_parse_case_rejects_opening_page_that_disagrees_with_file_name() -> None:
    row = {**BROWN, "first_page": "484"}
    with pytest.raises(UpstreamError, match="opening page"):
        parse_case(347, row)


def oversize_gateway() -> HttpGateway:
    small = Settings(
        env="development",
        min_host_interval_seconds=0,
        request_timeout_seconds=2,
        max_response_bytes=64_000,
    )

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/us/347/VolumeMetadata.json":
            return httpx.Response(200, json=VOLUME_347)
        if request.url.path == "/us/347/CasesMetadata.json":
            return httpx.Response(200, content=b" " * 70_000)
        if request.url.path == "/us/347/cases/":
            links = "".join(
                f"<tr><td><a href='https://static.case.law/us/347/cases/{name}.json'>{name}.json"
                "</a></td></tr>"
                for name in ("0482-01", "0483-01", "0483-02", "0484-01")
            )
            return httpx.Response(200, text=f"<table>{links}</table>")
        return httpx.Response(404, text="Not Found")

    return HttpGateway(small, transport=httpx.MockTransport(handler), resolve_dns=False)


async def test_oversize_volume_metadata_falls_back_to_file_ids_for_a_page_search() -> None:
    http = oversize_gateway()
    result = await call_adapter(
        USReportsAdapter(http), "cases.search", {"volume": 347, "first_page": 483}
    )
    await http.close()

    data = result.data
    assert data["metadata_available"] is False and data["cases"] == []
    assert len(result.primitives) == 2
    assert all(p.attributes["metadata_available"] is False for p in result.primitives)
    assert all("official_citation" not in p.identifiers for p in result.primitives)
    assert [r["case_file_id"] for r in data["file_ids_only"]] == ["0483-01", "0483-02"]
    assert data["ambiguous"] is True
    assert any("cases.get" in note for note in data["notes"])
    assert result.source_urls[-1] == "https://static.case.law/us/347/cases/"


async def test_oversize_volume_name_search_fails_with_a_stated_reason() -> None:
    http = oversize_gateway()
    with pytest.raises(UpstreamResponseTooLarge, match="first_page"):
        await call_adapter(USReportsAdapter(http), "cases.search", {"volume": 347, "name": "Brown"})
    await http.close()


async def test_a_case_list_that_cannot_be_read_is_not_an_empty_answer(settings) -> None:
    good = case_row("0483-01", "Brown v. Board of Education", "Brown v. Board")
    options = {"volume": 347, "name": "nobody"}

    async def ask(rows):
        http = gateway(settings, router(rows))
        try:
            return await call_adapter(USReportsAdapter(http), "cases.search", options)
        finally:
            await http.close()

    assert (await ask([good])).data["cases"] == []
    for rows in ([], [{"title": "Brown"}]):
        with pytest.raises(UpstreamError):
            await ask(rows)
    result = await ask([good, {"title": "Brown"}])
    assert any("1 of 2 rows" in note for note in result.data["notes"])


async def test_a_case_without_its_opinions_list_is_an_error(settings) -> None:
    body = {key: value for key, value in BODY.items() if key != "opinions"}

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("0483-01.json"):
            return httpx.Response(200, json={**BROWN, "casebody": body})
        return router([])(request)

    http = gateway(settings, handler)
    with pytest.raises(UpstreamError):
        await call_adapter(
            USReportsAdapter(http), "cases.get", {"volume": 347, "case_file_id": "0483-01"}
        )
    await http.close()
