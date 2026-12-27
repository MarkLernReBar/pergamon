from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import (
    InvalidOptions,
    ProviderNotConfigured,
    ResourceNotFound,
    UpstreamError,
    UpstreamRejected,
)
from pergamon.http import HttpGateway
from pergamon.providers import sec_fulltext
from pergamon.providers.sec_fulltext import build_adapters

WINDOW = {"from_date": "2026-12-01", "to_date": "2026-12-20"}
EXECUTIVE = {"event": "executive_change", **WINDOW}


@pytest.fixture
def settings(settings):
    settings.contact_email = "data@example.org"
    return settings


def hit(number: int, *, file: str = "main.htm", sequence: int = 1, **changes: object) -> dict:
    """One row in the shape the publisher returns."""
    accession = f"0001482541-26-{number:06d}"
    source = {
        "ciks": ["0001482541"],
        "period_ending": "2026-11-03",
        "file_num": ["001-41266"],
        "display_names": ["Harbor Example Corp  (HBR, HBRWW)  (CIK 0001482541)"],
        "xsl": None,
        "sequence": sequence,
        "root_forms": ["8-K"],
        "file_date": "2026-12-15",
        "biz_states": ["CO"],
        "sics": ["6199"],
        "form": "8-K",
        "adsh": accession,
        "film_num": ["261648896"],
        "biz_locations": ["Louisville, CO"],
        "file_type": "8-K",
        "ma_i_individual": None,
        "file_description": "8-K",
        "inc_states": ["NV"],
        "items": ["5.02", "9.01"],
    }
    source.update(changes)
    return {"_index": "edgar_file", "_id": f"{accession}:{file}", "_score": 1.0, "_source": source}


def other(name: str, cik: str) -> dict[str, object]:
    return {"display_names": [f"{name}  (CIK {cik})"], "ciks": [cik]}


TWO_FILERS = {
    "display_names": [
        "Parent Example Corp  (PEX)  (CIK 0000000055)",
        "HARBOR GAS & ELECTRIC Co  (HGE)  (CIK 0000000066)",
    ],
    "ciks": ["0000000055", "0000000066"],
    "biz_states": ["TX", "CA"],
    "biz_locations": ["Houston, TX", "Oakland, CA"],
}


def payload(rows: list[dict], start: int, total: int | None = None, relation: str = "eq") -> dict:
    return {
        "took": 5,
        "timed_out": False,
        "_shards": {"total": 50, "successful": 50, "skipped": 0, "failed": 0},
        "hits": {
            "total": {"value": len(rows) if total is None else total, "relation": relation},
            "max_score": 1.0,
            "hits": rows[start : start + 100],
        },
        "query": {"from": start, "size": 100},
    }


def serve(settings, rows: list[dict], *, total: int | None = None, relation: str = "eq"):
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        start = int(request.url.params["from"])
        return httpx.Response(200, json=payload(rows, start, total, relation))

    return adapter_for(settings, handle), seen


TICKERS = {
    str(at): {"cik_str": cik, "ticker": ticker, "title": name}
    for at, (cik, ticker, name) in enumerate(
        [
            (1482541, "HBR", "HARBOR EXAMPLE CORP"),
            (1482541, "HBRWW", "HARBOR EXAMPLE CORP"),
            (77, "LTH", "Lighthouse Example Group Inc"),
            (88, "NRT", "Northline Inc"),
            (89, "NRTH", "Northline Hospitality Corp"),
            (90, "SGA", "Summit Gas Example Co"),
            (91, "SWA", "Summit Water Example Co"),
        ]
    )
}


def with_tickers(settings, rows: list[dict]):
    """The list of companies with a ticker, and the text search behind it."""
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "www.sec.gov":
            return httpx.Response(200, json=TICKERS)
        cik = request.url.params.get("ciks")
        found = [row for row in rows if cik is None or cik in row["_source"]["ciks"]]
        return httpx.Response(200, json=payload(found, int(request.url.params["from"])))

    return adapter_for(settings, handle), seen


def adapter_for(settings, handle):
    http = HttpGateway(settings, transport=httpx.MockTransport(handle), resolve_dns=False)
    return build_adapters(settings, http)[0]


async def test_search_request_and_row(settings) -> None:
    adapter, seen = serve(settings, [hit(96)])
    result = await call_adapter(
        adapter,
        "filings.search",
        {"query": "data  breach", "forms": ["8-k", "def 14a", "8-K"], "cik": "1482541", **WINDOW},
    )
    request = seen[0]
    assert (request.url.host, request.url.path) == ("efts.sec.gov", "/LATEST/search-index")
    assert dict(request.url.params) == {
        "q": '"data breach"',
        "startdt": "2026-12-01",
        "enddt": "2026-12-20",
        "forms": "8-K,DEF 14A",
        "ciks": "0001482541",
        "from": "0",
    }
    folder = "https://www.sec.gov/Archives/edgar/data/1482541/000148254126000096"
    index = f"{folder}/0001482541-26-000096-index.htm"
    assert result.data["filings"] == [
        {
            "company": "Harbor Example Corp",
            "ticker": "HBR",
            "tickers": ["HBR", "HBRWW"],
            "cik": "0001482541",
            "form": "8-K",
            "filed": "2026-12-15",
            "period": "2026-11-03",
            "business_locations": ["Louisville, CO"],
            "business_states": ["CO"],
            "sic_codes": ["6199"],
            "items": ["5.02", "9.01"],
            "other_filers": [],
            "accession_number": "0001482541-26-000096",
            "matched_documents": [
                {
                    "file": "main.htm",
                    "type": "8-K",
                    "description": "8-K",
                    "main_document": True,
                    "url": f"{folder}/main.htm",
                }
            ],
            "filing_url": f"{folder}/main.htm",
            "filing_index_url": index,
        }
    ]
    assert (result.data["count"], result.data["total"]) == (1, 1)
    assert "does not prove" in result.data["note"]
    assert "not opened" in result.data["note"]
    assert "in order of relevance, not date" in result.data["note"]
    assert "another page" not in result.data["note"]
    assert result.source_urls == [str(request.url)]
    filing = result.primitives[0]
    assert filing.kind == "filing"
    assert filing.id == "sec-fulltext:0001482541-26-000096"
    assert filing.title == "Harbor Example Corp (HBR): 8-K filed 2026-12-15"
    assert filing.identifiers == {
        "cik": "0001482541",
        "accession_number": "0001482541-26-000096",
        "ticker": "HBR",
    }
    assert filing.filed_at == datetime(2026, 12, 15, tzinfo=UTC)
    assert filing.period_end == datetime(2026, 11, 3, tzinfo=UTC)


async def test_search_always_sends_both_dates(settings) -> None:
    adapter, seen = serve(settings, [])
    await call_adapter(adapter, "filings.search", {"query": "Snowflake"})
    today = datetime.now(UTC).date()
    assert seen[0].url.params["startdt"] == "2001-01-01"
    assert date.fromisoformat(seen[0].url.params["enddt"]) - today <= timedelta(days=1)


@pytest.mark.parametrize(
    ("query", "match", "sent"),
    [
        ('"Snowflake"', "phrase", '"Snowflake"'),
        ("AT&T", "phrase", '"AT&T"'),
        ("new -chief, officer*", "all_words", '"new" "chief" "officer"'),
        ('"chief financial officer" C++', "all_words", '"chief financial officer" "C++"'),
        ("Snowflake Databricks", "any_words", '"Snowflake" OR "Databricks"'),
        (
            "\u201cchief financial officer\u201d hire",
            "all_words",
            '"chief financial officer" "hire"',
        ),
        ("Snowflake,Databricks; 10,000", "any_words", '"Snowflake" OR "Databricks" OR "10,000"'),
        ('"Portland OR" office', "all_words", '"Portland OR" "office"'),
        ('"Portland OR"', "phrase", '"Portland OR"'),
        ("data breach\\", "phrase", '"data breach"'),
    ],
)
async def test_query_forms(settings, query: str, match: str, sent: str) -> None:
    adapter, seen = serve(settings, [])
    await call_adapter(adapter, "filings.search", {"query": query, "match": match})
    assert seen[0].url.params["q"] == sent


async def test_documents_of_one_filing_are_merged(settings) -> None:
    rows = [
        hit(1, file="ex99.htm", sequence=2, file_type="EX-99.1", file_description="PRESS RELEASE"),
        hit(2, file="ex 10.htm", sequence=3, file_type="EX-10.1"),
        hit(1),
    ]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(adapter, "filings.search", {"query": "Snowflake", **WINDOW})
    merged, exhibit_only = result.data["filings"]
    assert [d["type"] for d in merged["matched_documents"]] == ["EX-99.1", "8-K"]
    assert merged["filing_url"].endswith("/main.htm")
    # The main document did not match, so its file name is unknown and the index is linked.
    assert exhibit_only["filing_url"].endswith("/0001482541-26-000002-index.htm")
    assert exhibit_only["matched_documents"][0]["url"].endswith("/ex%2010.htm")
    assert [link.rel for link in result.primitives[0].documents] == ["exhibit", "main_document"]
    assert (result.data["count"], result.data["total"]) == (2, 3)


async def test_search_pages_reach_every_filing_once(settings) -> None:
    adapter, seen = serve(settings, [hit(n) for n in range(250)])
    found: list[str] = []
    offset = 0
    counts = []
    for _ in range(6):
        result = await call_adapter(
            adapter,
            "filings.search",
            {"query": "Snowflake", "limit": 60, "offset": offset, **WINDOW},
        )
        found += [primitive.id for primitive in result.primitives]
        counts.append(result.data["count"])
        assert result.page.total == 250
        assert "Match on accession_number" in result.data["note"]
        if result.page.next_cursor is None:
            break
        offset = int(result.page.next_cursor)
    assert counts == [60, 60, 60, 60, 10]
    assert len(found) == len(set(found)) == 250
    assert {request.url.params["from"] for request in seen} == {"0", "100", "200"}


async def test_full_page_does_not_cost_a_second_request(settings) -> None:
    adapter, seen = serve(settings, [hit(n) for n in range(150)])
    options = {"query": "Snowflake", "limit": 100, **WINDOW}
    result = await call_adapter(adapter, "filings.search", options)
    assert len(seen) == 1
    assert (result.data["count"], result.page.next_cursor) == (100, "100")


async def test_offset_past_the_end_is_empty(settings) -> None:
    adapter, _ = serve(settings, [hit(1)])
    result = await call_adapter(
        adapter, "filings.search", {"query": "Snowflake", "offset": 500, **WINDOW}
    )
    assert result.data["filings"] == []
    assert result.page.next_cursor is None


async def test_exclude_company_is_counted(settings) -> None:
    rows = [hit(1), hit(2, **other("Quiet Example Inc", "0000000077"))]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(
        adapter, "filings.search", {"query": "Harbor", "exclude_cik": "1482541", **WINDOW}
    )
    assert [row["company"] for row in result.data["filings"]] == ["Quiet Example Inc"]
    assert "Left out 1 filing by the excluded company" in result.data["note"]
    assert "total still counts their documents" in result.data["note"]
    assert result.data["filings"][0]["ticker"] is None
    assert "ticker" not in result.primitives[0].identifiers


async def test_exclude_company_also_covers_a_second_filer(settings) -> None:
    adapter, _ = serve(settings, [hit(1, **TWO_FILERS)])
    options = {"query": "Harbor", "exclude_cik": "66", **WINDOW}
    result = await call_adapter(adapter, "filings.search", options)
    assert (result.data["count"], result.data["total"]) == (0, 1)
    assert "No filing left to show" in result.data["note"]
    # An empty page still says why it is empty.
    assert "Left out 1 filing by the excluded company" in result.data["note"]
    assert "Private companies" not in result.data["note"]


@pytest.mark.parametrize("total", [(10_000, "gte"), (12_000, "eq")])
async def test_results_past_the_cap_are_named(settings, total: tuple[int, str]) -> None:
    rows = [hit(n) for n in range(100)] * 101
    adapter, seen = serve(settings, rows, total=total[0], relation=total[1])
    options = {"query": "Snowflake", **WINDOW}
    result = await call_adapter(adapter, "filings.search", {**options, "offset": 9_950})
    assert result.data["total_is_minimum"] is (total[1] == "gte")
    assert "shows only the first 10,000" in result.data["note"]
    last = await call_adapter(
        adapter, "filings.search", {**options, "offset": 9_990, "exclude_cik": "1482541"}
    )
    assert last.page.next_cursor is None
    assert "shows only the first 10,000" in last.data["note"]
    assert {request.url.params["from"] for request in seen} == {"9900"}


async def test_search_reports_repeats_between_pages(settings) -> None:
    rows = [hit(n) for n in range(100)] + [hit(99), hit(200)]
    adapter, _ = serve(settings, rows)
    options = {"query": "Snowflake", "limit": 50, **WINDOW}
    result = await call_adapter(adapter, "filings.search", {**options, "offset": 60})
    assert "changed or repeated results between pages" in result.data["note"]
    result = await call_adapter(adapter, "filings.search", options)
    assert "changed or repeated" not in result.data["note"]


async def test_no_match_is_not_an_error(settings) -> None:
    adapter, _ = serve(settings, [])
    result = await call_adapter(adapter, "filings.search", {"query": "zzqx", **WINDOW})
    assert (result.data["filings"], result.data["total"], result.primitives) == ([], 0, [])
    assert "No filing matched" in result.data["note"]
    assert "exact phrase" not in result.data["note"]
    assert "SEC names" not in result.data["note"]
    phrase = {"query": "customer of zzqx", "forms": ["10K"], **WINDOW}
    result = await call_adapter(adapter, "filings.search", phrase)
    assert "Set match to all_words" in result.data["note"]
    assert "Check that forms uses SEC names" in result.data["note"]


async def test_blank_and_shared_fields(settings) -> None:
    row = hit(
        3,
        display_names=[
            "Sample Person  (CIK 0000000055)",
            "Example (Delaware) Holdings  (EXH)  (CIK 0000000066)",
        ],
        ciks=["0000000055", "0000000066"],
        biz_states=[],
        biz_locations=[],
        period_ending=None,
    )
    adapter, _ = serve(settings, [row])
    result = await call_adapter(adapter, "filings.search", {"query": "x1", "cik": "66", **WINDOW})
    found = result.data["filings"][0]
    assert (found["company"], found["ticker"]) == ("Example (Delaware) Holdings", "EXH")
    assert found["other_filers"] == [{"name": "Sample Person", "cik": "0000000055"}]
    assert found["business_locations"] is None
    assert found["period"] is None
    assert "no full business address" in found["location_note"]
    assert "cover every company in this filing" in found["location_note"]


async def test_events_filter_locally_and_report_a_full_read(settings) -> None:
    rows = [
        hit(1, file_date="2026-12-02"),
        hit(1, file="ex99.htm", sequence=2, file_date="2026-12-02"),
        hit(2, items=["2.02"]),
        hit(3, form="8-K/A", file_date="2026-12-16"),
        # 15.02 must not pass for 5.02.
        hit(4, items=["15.02"]),
    ]
    adapter, seen = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", EXECUTIVE)
    params = seen[0].url.params
    assert (params["q"], params["forms"]) == ("", "8-K")
    assert (params["startdt"], params["enddt"]) == ("2026-12-01", "2026-12-20")
    assert [row["filed"] for row in result.data["filings"]] == ["2026-12-16", "2026-12-02"]
    assert result.primitives[1].title == (
        "Harbor Example Corp (HBR): executive change, 8-K filed 2026-12-02"
    )
    assert (result.data["complete"], result.data["total"], result.page.total) == (True, 2, 2)
    assert result.data["item"] == "5.02"
    assert "documents in 8-K filings from 2026-12-01 to 2026-12-20." in result.data["note"]
    assert "Read all 5 documents" in result.data["note"]
    assert "does not prove a hire" in result.data["note"]
    # The amendment is on this page only.
    assert "/A amend an earlier report" in result.data["note"]
    second = await call_adapter(adapter, "events.search", {**EXECUTIVE, "offset": 1})
    assert "/A" not in second.data["note"]


@pytest.mark.parametrize(
    ("asked", "filed"),
    [
        ("The Harbor Company", "HARBOR CO /OH/"),
        ("Harbor Corporation", "Harbor Corp."),
        ("Harbor Tire and Rubber Co.", "HARBOR TIRE & RUBBER CO /OH/"),
        ("Harbor Data & Gas", "HARBOR DATA AND GAS INC /DE/"),
        ("Bio-Harbor, Inc.", "BIO HARBOR Corp"),
        ("BioHarbor", "BIO-HARBOR Corp"),
        ("Harbor Space Mobile", "Harbor SpaceMobile, Inc."),
        ("O'Harbor", "O HARBOR AUTOMOTIVE INC"),
        ("Caf\u00e9 Harbor", "CAFE HARBOR INC"),
        ("Harbor N.V.", "HARBOR N V"),
        ("A.O. Harbor", "HARBOR A O CORP"),
        ("A. O. Harbor", "AO HARBOR INC"),
        ("Harbor", "Harbor.ai Holdings, Inc."),
        ("Harbor.com, Inc.", "HARBOR COM INC"),
        ("H3", "H3.ai, Inc."),
        ("The Limited", "Limited Brands, Inc."),
        ("CoHarbor", "Co-Harbor, Inc."),
    ],
)
async def test_events_company_name_spellings(settings, asked: str, filed: str) -> None:
    rows = [hit(1, **other(filed, "0000000077")), hit(2, **other("Quiet Corp", "0000000088"))]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", {**EXECUTIVE, "company": asked})
    assert [row["cik"] for row in result.data["filings"]] == ["0000000077"]


@pytest.mark.parametrize(
    ("asked", "filed", "lookalikes"),
    [
        ("Harbor & Harbor", "HARBOR & HARBOR", ["Harbor Controls International plc"]),
        ("Co-Harbor", "Co-Harbor, Inc.", ["QUEST HARBOR INC", "Harbor Co"]),
        ("AG Harbor Trust", "AG Harbor Trust, Inc.", ["Quiet Harbor Trust"]),
    ],
)
async def test_events_company_filter_leaves_out_lookalikes(
    settings, asked: str, filed: str, lookalikes: list[str]
) -> None:
    names = [filed, *lookalikes]
    rows = [hit(n, **other(name, f"{n:010d}")) for n, name in enumerate(names, 1)]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", {**EXECUTIVE, "company": asked})
    assert [row["company"] for row in result.data["filings"]] == [filed]


async def test_events_company_and_state_filters(settings) -> None:
    rows = [
        hit(1),
        hit(2, biz_states=["TX"], **other("Harborview Example Inc", "0000000077")),
        hit(3, biz_states=[], **other("HARBOR LIGHTS, INC.", "0000000088")),
        hit(4, biz_states=["TX"], **other("Lights of Harbor Co", "0000000099")),
        hit(5, biz_states=["2M"], **other("Abroad Example AG", "0000000111")),
    ]
    adapter, _ = serve(settings, rows)
    by_name = await call_adapter(adapter, "events.search", {**EXECUTIVE, "company": "harbor"})
    # A word fragment such as Harborview is a different company.
    assert {row["cik"] for row in by_name.data["filings"]} == {
        "0001482541",
        "0000000088",
        "0000000099",
    }
    both = await call_adapter(
        adapter, "events.search", {**EXECUTIVE, "company": "Lights Harbor", "state": "tx"}
    )
    assert [row["company"] for row in both.data["filings"]] == ["Lights of Harbor Co"]
    assert "Left out 1 filing of this event with no business state" in both.data["note"]
    abroad = await call_adapter(adapter, "events.search", {**EXECUTIVE, "state": "2m"})
    assert [row["company"] for row in abroad.data["filings"]] == ["Abroad Example AG"]


async def test_events_empty_answer_says_what_could_hide_a_match(settings) -> None:
    adapter, _ = serve(settings, [hit(1)])
    result = await call_adapter(
        adapter, "events.search", {**EXECUTIVE, "company": "Quiet Example", "state": "UK"}
    )
    assert (result.data["count"], result.data["complete"]) == (0, True)
    for text in ("Use cik to be sure", "Check that UK is the SEC code", "Form 6-K"):
        assert text in result.data["note"]
    assert "look further back" not in result.data["note"]
    early = {"event": "cyber_incident", "from_date": "2020-06-01", "to_date": "2020-06-20"}
    adapter, _ = serve(settings, [])
    result = await call_adapter(adapter, "events.search", early)
    assert "began in December 2023" in result.data["note"]
    assert "name another way" not in result.data["note"]


@pytest.mark.parametrize(
    ("options", "company"),
    [
        ({"company": "Harbor Gas"}, "HARBOR GAS & ELECTRIC Co"),
        ({"cik": "66"}, "HARBOR GAS & ELECTRIC Co"),
        ({}, "Parent Example Corp"),
    ],
)
async def test_events_lead_with_the_company_asked_for(settings, options, company: str) -> None:
    adapter, _ = serve(settings, [hit(1, **TWO_FILERS)])
    result = await call_adapter(adapter, "events.search", {**EXECUTIVE, **options})
    [row] = result.data["filings"]
    assert row["company"] == result.primitives[0].entity_name == company
    assert len(row["other_filers"]) == 1
    assert "cover every company in this filing" in row["location_note"]
    assert "See other_filers" in result.data["note"]


async def test_events_partial_read_is_never_called_complete(settings) -> None:
    rows = [hit(n, items=["5.02"] if n % 1_000 == 0 else ["8.01"]) for n in range(2_600)]
    adapter, seen = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", EXECUTIVE)
    assert len(seen) == sec_fulltext.EVENT_PAGES == 25
    assert (result.data["complete"], result.data["total"], result.page.total) == (False, None, None)
    assert (result.data["count"], result.page.next_cursor) == (3, None)
    note = result.data["note"]
    assert "Read 2,500 of 2,600 documents" in note
    assert "Newer filings may be among those missing" in note
    assert "Use fewer days, or cik for one company" in note


async def test_events_past_the_cap_are_not_complete(settings) -> None:
    rows = [hit(n) for n in range(100)] * 101
    adapter, seen = serve(settings, rows, total=10_000, relation="gte")
    result = await call_adapter(adapter, "events.search", EXECUTIVE)
    assert result.data["complete"] is False
    assert "of 10,000 or more documents" in result.data["note"]
    assert len(seen) == 25
    # A count that is only a minimum proves nothing, even when every row was read.
    adapter, _ = serve(settings, [hit(1)], relation="gte")
    result = await call_adapter(adapter, "events.search", EXECUTIVE)
    assert (result.data["complete"], result.data["total"]) == (False, None)


async def test_events_pages_are_newest_first_and_return_each_filing_once(settings) -> None:
    # Documents of one filing are far apart, as the publisher gives no order.
    rows = [
        hit(n, file=f"d{part}.htm", sequence=part, file_date=f"2026-12-{n % 20 + 1:02d}")
        for part in (1, 2, 3)
        for n in range(150)
    ]
    adapter, _ = serve(settings, rows)
    found: list[dict] = []
    offset = 0
    for _ in range(4):
        result = await call_adapter(
            adapter, "events.search", {**EXECUTIVE, "limit": 50, "offset": offset}
        )
        assert (result.data["complete"], result.data["total"]) == (True, 150)
        found += result.data["filings"]
        if result.page.next_cursor is None:
            break
        offset = int(result.page.next_cursor)
    assert offset == 100
    assert len(found) == len({row["accession_number"] for row in found}) == 150
    assert all(len(row["matched_documents"]) == 3 for row in found)
    filed = [row["filed"] for row in found]
    assert filed == sorted(filed, reverse=True)
    past = await call_adapter(adapter, "events.search", {**EXECUTIVE, "offset": 150})
    assert (past.data["count"], past.data["total"]) == (0, 150)
    assert "offset is past the end of 150 filings" in past.data["note"]
    assert "No matching filing" not in past.data["note"]


async def test_events_repeated_documents_mean_incomplete(settings) -> None:
    rows = [hit(n) for n in range(50)] + [hit(5), hit(200)]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", {**EXECUTIVE, "limit": 100})
    ids = [primitive.id for primitive in result.primitives]
    assert len(ids) == len(set(ids)) == 51
    assert all(len(row["matched_documents"]) == 1 for row in result.data["filings"])
    assert (result.data["complete"], result.data["total"]) == (False, None)
    assert "repeated results between pages. Try again" in result.data["note"]


async def test_events_count_that_moves_means_incomplete(settings) -> None:
    rows = [hit(n, items=["1.03"] if n == 100 else ["8.01"]) for n in range(250)]

    def handle(request: httpx.Request) -> httpx.Response:
        start = int(request.url.params["from"])
        # One earlier document goes away, so the bankruptcy slides into the page already read.
        return httpx.Response(200, json=payload(rows if start == 0 else rows[1:], start))

    result = await call_adapter(
        adapter_for(settings, handle), "events.search", {"event": "bankruptcy", **WINDOW}
    )
    assert (result.data["count"], result.data["complete"]) == (0, False)
    assert "This list is not complete" in result.data["note"]


@pytest.mark.parametrize("items", [None, [], [5.02], ["Item 5.02"]])
async def test_events_unreadable_items_are_reported(settings, items) -> None:
    adapter, _ = serve(settings, [hit(1, items=items)])
    with pytest.raises(UpstreamError, match="no readable 8-K item numbers"):
        await call_adapter(adapter, "events.search", EXECUTIVE)
    rows = [hit(1, items=items), hit(2, items=items, **other("Quiet Inc", "0000000077")), hit(3)]
    adapter, _ = serve(settings, rows)
    result = await call_adapter(adapter, "events.search", EXECUTIVE)
    assert (result.data["count"], result.data["complete"], result.data["total"]) == (1, False, None)
    assert "no readable item number for 2 filings" in result.data["note"]
    quiet = await call_adapter(adapter, "events.search", {**EXECUTIVE, "company": "Quiet"})
    assert "no readable item number for 1 filing," in quiet.data["note"]


@pytest.mark.parametrize(("options", "days"), [({}, 6), ({"cik": "1482541"}, 365)])
async def test_events_default_dates(settings, options: dict[str, str], days: int) -> None:
    adapter, seen = serve(settings, [])
    result = await call_adapter(adapter, "events.search", {"event": "bankruptcy", **options})
    start, end = (date.fromisoformat(seen[0].url.params[k]) for k in ("startdt", "enddt"))
    assert (end - start).days == days
    assert result.data["from_date"] == start.isoformat()
    assert f" from {start} to {end}." in result.data["note"]
    assert "Set from_date to look further back." in result.data["note"]
    assert result.data["filings"] == []
    assert result.data["complete"] is True


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("filings.search", {}),
        ("filings.search", {"query": "--"}),
        ("filings.search", {"query": "cats OR dogs", "match": "any_words"}),
        ("filings.search", {"query": "Snowflake OR Databricks"}),
        ("filings.search", {"query": '"data breach" ransomware'}),
        ("filings.search", {"query": '"Snowflake" "Databricks"'}),
        ("filings.search", {"query": "\u201cdata breach\u201d \u201cransomware\u201d"}),
        ("filings.search", {"query": "ok", "forms": ["8-K/A"]}),
        ("filings.search", {"query": "ok", "cik": "\uff11\uff12\uff13"}),
        ("filings.search", {"query": "ok", "forms": ["8-K&q=x"]}),
        ("filings.search", {"query": "ok", "cik": "12345678901"}),
        ("filings.search", {"query": "ok", "cik": "12", "exclude_cik": "0012"}),
        ("filings.search", {"query": "ok", "from_date": "2000-12-31"}),
        ("filings.search", {"query": "ok", "from_date": "2026-02-01", "to_date": "2026-01-01"}),
        ("filings.search", {"query": "ok", "offset": 10_000}),
        ("filings.search", {"query": "ok", "items": "5.02"}),
        ("events.search", {}),
        ("events.search", {"event": "5.02"}),
        ("events.search", {"event": "results", "state": "Texas"}),
        ("events.search", {"event": "results", "state": "12"}),
        ("events.search", {"event": "results", "company": "The"}),
        ("events.search", {"event": "results", "from_date": "2026-01-01", "to_date": "2026-02-01"}),
        ("events.search", {"event": "results", "from_date": "2003-01-01"}),
    ],
)
async def test_invalid_options(settings, capability: str, options: dict[str, object]) -> None:
    adapter, seen = serve(settings, [])
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)
    assert seen == []


async def test_form_with_an_amendment_mark_is_explained(settings) -> None:
    adapter, _ = serve(settings, [])
    with pytest.raises(ValidationError, match="Leave /A off 10-K/A. Amendments are always"):
        await call_adapter(adapter, "filings.search", {"query": "ok", "forms": ["10-K/A"]})


async def test_events_allow_a_long_range_for_one_company(settings) -> None:
    adapter, seen = serve(settings, [])
    result = await call_adapter(
        adapter,
        "events.search",
        {"event": "results", "cik": "1482541", "from_date": "2020-01-01", "to_date": "2026-01-01"},
    )
    assert "by this company from 2020-01-01 to 2026-01-01." in result.data["note"]
    assert seen[0].url.params["ciks"] == "0001482541"


@pytest.mark.parametrize("name", ["adsh", "file_date", "form", "items", "display_names", "ciks"])
async def test_missing_field_is_named(settings, name: str) -> None:
    row = hit(1)
    del row["_source"][name]
    adapter, _ = serve(settings, [row])
    with pytest.raises(UpstreamError, match=name):
        await call_adapter(adapter, "filings.search", {"query": "Snowflake", **WINDOW})


@pytest.mark.parametrize(
    ("changes", "options", "message"),
    [
        ({"file_date": "2026-11-30"}, {}, "date filter"),
        ({"root_forms": ["10-K"]}, {"forms": ["8-K"]}, "form filter"),
        ({}, {"cik": "99"}, "company filter"),
    ],
)
async def test_ignored_filters_are_an_error(settings, changes, options, message: str) -> None:
    adapter, _ = serve(settings, [hit(1, **changes)])
    with pytest.raises(UpstreamError, match=message):
        await call_adapter(adapter, "filings.search", {"query": "ok", **options, **WINDOW})


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"timed_out": True}, "only part"),
        ({"_shards": {"failed": 1}}, "only part"),
        ({"query": {"from": 100}}, "different page"),
        ({"hits": {"total": {"value": 40, "relation": "eq"}, "hits": []}}, "returned 0 documents"),
        ({"hits": {"total": {"relation": "eq"}, "hits": []}}, "value is missing"),
    ],
)
async def test_partial_replies_are_an_error(settings, changes: dict, message: str) -> None:
    adapter = adapter_for(
        settings, lambda _: httpx.Response(200, json={**payload([], 0), **changes})
    )
    with pytest.raises(UpstreamError, match=message):
        await call_adapter(adapter, "events.search", {"event": "other", **WINDOW})


async def test_no_request_is_sent_without_a_contact(settings) -> None:
    settings.contact_email = None
    adapter, seen = serve(settings, [])
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_CONTACT_EMAIL"):
        adapter.check_configuration()
    for capability, options in (
        ("filings.search", {"query": "Snowflake"}),
        ("events.search", {"event": "results"}),
    ):
        with pytest.raises(ProviderNotConfigured, match="PERGAMON_CONTACT_EMAIL"):
            await call_adapter(adapter, capability, options)
    assert seen == []


async def test_contact_is_declared_and_refusal_is_reported(settings) -> None:
    agents: list[str] = []

    def refuse(request: httpx.Request) -> httpx.Response:
        agents.append(request.headers["user-agent"])
        return httpx.Response(403)

    with pytest.raises(UpstreamRejected, match="shared or cloud network"):
        await call_adapter(adapter_for(settings, refuse), "filings.search", {"query": "Snowflake"})
    assert agents == [f"{settings.user_agent_header} data@example.org"]


def test_event_item_numbers() -> None:
    assert {event: code for event, (code, _, _) in sec_fulltext.EVENTS.items()} == {
        "major_agreement": "1.01",
        "agreement_ended": "1.02",
        "bankruptcy": "1.03",
        "cyber_incident": "1.05",
        "acquisition_or_sale_completed": "2.01",
        "results": "2.02",
        "new_debt": "2.03",
        "exit_or_layoff_costs": "2.05",
        "impairment": "2.06",
        "delisting_notice": "3.01",
        "auditor_change": "4.01",
        "restatement": "4.02",
        "control_change": "5.01",
        "executive_change": "5.02",
        "other": "8.01",
    }
    assert set(sec_fulltext.EVENTS) == set(sec_fulltext.Event.__args__)


async def test_events_role_searches_the_titles(settings) -> None:
    adapter, seen = serve(settings, [hit(1)])
    asked = {
        "event": "executive_change",
        "role": "security_chief",
        "from_date": "2026-01-01",
        "to_date": "2026-12-20",
    }
    result = await call_adapter(adapter, "events.search", asked)
    assert seen[0].url.params["q"] == (
        '"Chief Information Security Officer" OR "Chief Security Officer"'
    )
    assert result.data["role"] == "security_chief"
    assert "may hold another role" in result.data["note"]
    with pytest.raises(ValidationError, match="role goes with"):
        await call_adapter(adapter, "events.search", {**asked, "event": "cyber_incident"})
    with pytest.raises(ValidationError, match="at most 366 days"):
        await call_adapter(adapter, "events.search", {**asked, "from_date": "2024-01-01"})


@pytest.mark.parametrize(
    ("asked", "cik"),
    [("Lighthouse Example", 77), ("northline inc", 88), ("Harbor Example", 1482541)],
)
async def test_events_look_up_a_company_by_name_for_a_long_range(settings, asked, cik) -> None:
    adapter, seen = with_tickers(settings, [])
    result = await call_adapter(
        adapter,
        "events.search",
        {"event": "cyber_incident", "company": asked, "from_date": "2024-01-01"},
    )
    assert [request.url.host for request in seen] == ["www.sec.gov", "efts.sec.gov"]
    assert seen[1].url.params["ciks"] == f"{cik:010}"
    assert seen[1].url.params["startdt"] == "2024-01-01"
    assert result.data["company_found"]["cik"] == f"{cik:010}"
    assert [str(request.url) for request in seen] == result.source_urls


async def test_events_of_a_named_company_go_back_a_year(settings) -> None:
    adapter, _ = with_tickers(settings, [])
    result = await call_adapter(adapter, "events.search", {"event": "other", "company": "Harbor"})
    first, last = (date.fromisoformat(result.data[key]) for key in ("from_date", "to_date"))
    assert (last - first).days == 365
    assert result.data["company_found"]["tickers"] == ["HBR", "HBRWW"]


async def test_events_name_the_choices_when_several_companies_fit(settings) -> None:
    adapter, seen = with_tickers(settings, [])
    long = {"event": "other", "from_date": "2024-01-01"}
    with pytest.raises(InvalidOptions, match=r"Summit Gas Example Co \(90\), Summit Water"):
        await call_adapter(adapter, "events.search", {**long, "company": "Summit"})
    with pytest.raises(ResourceNotFound, match="private, renamed or no longer listed"):
        await call_adapter(adapter, "events.search", {**long, "company": "Nowhere Mills"})
    assert {request.url.host for request in seen} == {"www.sec.gov"}
    # Without dates, the last days of every company are read in place of an error.
    result = await call_adapter(adapter, "events.search", {"event": "other", "company": "Summit"})
    assert "only these few days were read" in result.data["note"]
    assert "company_found" not in result.data
