from __future__ import annotations

import ast
import io
import json
import re
import sqlite3
from pathlib import Path

import httpx
import pytest
from conftest import call_adapter
from pydantic import ValidationError

from pergamon.errors import ProviderNotConfigured, ResourceNotFound, UpstreamError
from pergamon.primitives import Filing, Observation, Organization
from pergamon.providers import public_filings as pf
from pergamon.providers.public_filings import (
    FilingsImporter,
    FilingsStore,
    ImportBudgetExceeded,
    PublicFilingsAdapter,
    SnapshotReader,
    StoreError,
)

REVISION = "10990903244941e14a354db9882057f32968a2a7"
SNAPSHOT = pf.Snapshot(
    revision=REVISION, last_modified="2026-11-09T01:40:29.000Z", retrieved_at="2026-12-13T00:00:00"
)

APPLE_ISSUER = {
    "cik": "0000320193",
    "name": "Apple Inc.",
    "entityType": "operating",
    "sic": "3571",
    "sicDescription": "Electronic Computers",
    "tickers": '["AAPL"]',
    "exchanges": '["Nasdaq"]',
    "stateOfIncorporation": "CA",
    "fiscalYearEnd": "0926",
    "category": "Large accelerated filer",
}
HOSPITALITY_ISSUER = {
    **APPLE_ISSUER,
    "cik": "0001418121",
    "name": "Apple Hospitality REIT, Inc.",
    "sic": "6798",
    "sicDescription": "Real Estate Investment Trusts",
    "tickers": '["APLE"]',
    "exchanges": '["NYSE"]',
    "stateOfIncorporation": "VA",
}


def filing(accession: str, filed: str, form: str, document: str | None = None) -> dict[str, str]:
    return {
        "cik": "0000320193",
        "accessionNumber": accession,
        "filingDate": filed,
        "reportDate": "",
        "act": "34",
        "form": form,
        "fileNumber": "001-36743",
        "items": "",
        "size": "1000",
        "isXBRL": "1",
        "isInlineXBRL": "1",
        "primaryDocument": document or "",
        "primaryDocDescription": "",
    }


FILINGS = [
    filing("0000320193-24-000123", "2024-11-01", "10-K", "aapl-20240928.htm"),
    filing("0000320193-24-000081", "2024-08-02", "10-Q", "aapl-20240629.htm"),
    filing("0000320193-24-000050", "2024-05-03", "8-K"),
    filing("0001047469-02-007674", "2002-12-19", "10-K", "a2096490z10-k.htm"),
    filing("0000320193-94-000002", "1994-01-26", "10-Q"),
]


def fact(
    end: str, value: str, accn: str, filed: str, form: str = "10-K", unit: str = "USD"
) -> dict:
    return {
        "cik": "320193",
        "entity_name": "Apple Inc.",
        "taxonomy": "us-gaap",
        "tag": "AccountsPayableCurrent",
        "label": "Accounts Payable, Current",
        "unit": unit,
        "start": "",
        "end": end,
        "val": value,
        "accn": accn,
        "fy": "2024",
        "fp": "FY",
        "form": form,
        "filed": filed,
        "frame": "CY2024Q3I",
    }


FACTS = [
    fact("2024-09-28", "68960000000", "0000320193-24-000123", "2024-11-01"),
    fact("2023-09-30", "62611000000", "0000320193-23-000106", "2023-11-03"),
    fact("2024-06-29", "62566000000", "0000320193-24-000081", "2024-08-02", form="10-Q"),
    fact("2024-09-28", "1", "0000320193-24-000123", "2024-11-01", unit="shares"),
    {**fact("2024-09-28", "5", "0000320193-24-000123", "2024-11-01"), "tag": "Liabilities"},
]


@pytest.fixture
def store_dir(tmp_path: Path) -> Path:
    store = FilingsStore(tmp_path / pf.STORE_FILE, create=True)
    store.bind(SNAPSHOT)
    store.add_issuers(
        [APPLE_ISSUER, HOSPITALITY_ISSUER], {"ciks": ["0000320193"], "names": ["apple"]}
    )
    store.replace_rows(
        "filings",
        320193,
        FILINGS,
        scope={"all": True},
        parts=["sec/submissions/filings/part-00002.parquet"],
    )
    store.replace_rows(
        "facts",
        320193,
        FACTS,
        scope={"tags": None},
        parts=["sec/companyfacts/facts/part-00052.parquet"],
    )
    store.close()
    return tmp_path


@pytest.fixture
def adapter(store_dir: Path) -> PublicFilingsAdapter:
    return PublicFilingsAdapter(store_dir)


# --------------------------------------------------------------- adapter


def test_descriptor_records_terms_and_stays_a_distinct_provider() -> None:
    descriptor = PublicFilingsAdapter(None).descriptor
    assert descriptor.id == "edgar-snapshot"
    assert "syncster-data/economic-data" in descriptor.description
    assert "endorsed by the SEC" in (descriptor.attribution or "")
    assert "public-domain" in (descriptor.license or "")
    assert {c.id for c in descriptor.capabilities} == {
        "issuers.search",
        "filings.history",
        "financials.concept",
    }


async def test_unconfigured_adapter_fails_before_reading(tmp_path: Path) -> None:
    with pytest.raises(ProviderNotConfigured, match="PERGAMON_FILINGS_DIR"):
        await call_adapter(PublicFilingsAdapter(None), "issuers.search", {"query": "apple"})
    with pytest.raises(ProviderNotConfigured, match=pf.STORE_FILE):
        await call_adapter(PublicFilingsAdapter(tmp_path), "issuers.search", {"query": "apple"})


async def test_issuer_search_by_name_ticker_and_cik(adapter: PublicFilingsAdapter) -> None:
    by_name = await call_adapter(adapter, "issuers.search", {"query": "APPLE"})
    assert [i["name"] for i in by_name.data["issuers"]] == [
        "Apple Hospitality REIT, Inc.",
        "Apple Inc.",
    ]
    assert by_name.data["coverage"]["issuers_in_store"] == 2
    by_ticker = await call_adapter(adapter, "issuers.search", {"ticker": "aapl"})
    issuer = by_ticker.data["issuers"][0]
    assert issuer["cik"] == "0000320193"
    assert issuer["tickers"] == ["AAPL"]
    assert issuer["sic_description"] == "Electronic Computers"
    by_cik = await call_adapter(adapter, "issuers.search", {"cik": "1418121"})
    assert by_cik.data["issuers"][0]["tickers"] == ["APLE"]
    assert by_cik.attribution == pf.ATTRIBUTION
    assert by_cik.license == pf.LICENSE
    organization = by_cik.primitives[0]
    assert isinstance(organization, Organization)
    assert organization.identifiers == {"cik": "0001418121", "ticker": "APLE"}
    assert any(url.endswith("/sec/submissions/companies") for url in by_cik.source_urls)
    assert all("sec.gov" not in url for url in by_cik.source_urls)


async def test_issuer_search_miss_states_coverage_instead_of_returning_empty(
    adapter: PublicFilingsAdapter,
) -> None:
    with pytest.raises(ResourceNotFound, match="holds 2 issuers") as raised:
        await call_adapter(adapter, "issuers.search", {"query": "microsoft"})
    assert raised.value.details["issuers_in_store"] == 2


async def test_issuer_search_escapes_like_wildcards(adapter: PublicFilingsAdapter) -> None:
    with pytest.raises(ResourceNotFound):
        await call_adapter(adapter, "issuers.search", {"query": "%%"})


@pytest.mark.parametrize(
    ("capability", "options"),
    [
        ("issuers.search", {}),
        ("issuers.search", {"query": "apple", "ticker": "AAPL"}),
        ("issuers.search", {"cik": "abc"}),
        ("filings.history", {"cik": "12345678901"}),
        ("filings.history", {"cik": "320193", "filed_from": "2024/01/01"}),
        ("financials.concept", {"cik": "320193", "concept": "../x"}),
        ("financials.concept", {"cik": "320193", "concept": "A", "taxonomy": "custom"}),
    ],
)
async def test_invalid_options_are_rejected(
    adapter: PublicFilingsAdapter, capability: str, options: dict[str, object]
) -> None:
    with pytest.raises(ValidationError):
        await call_adapter(adapter, capability, options)


async def test_filing_history_lists_old_filings_newest_first_with_coverage(
    adapter: PublicFilingsAdapter,
) -> None:
    result = await call_adapter(adapter, "filings.history", {"cik": "0000320193", "limit": 3})
    data = result.data
    assert [f["accession_number"] for f in data["filings"]] == [
        "0000320193-24-000123",
        "0000320193-24-000081",
        "0000320193-24-000050",
    ]
    assert data["total"] == 5
    assert data["company"] == {"cik": "0000320193", "name": "Apple Inc."}
    assert data["coverage"]["newest_filing_date_in_snapshot"] == "2024-11-01"
    assert data["snapshot"]["revision"] == REVISION
    assert result.page is not None
    assert result.page.next_cursor == "3"
    first = data["filings"][0]
    assert first["form"] == "10-K"  # regression: act and form columns were once swapped
    assert first["is_xbrl"] is True
    assert first["document_url"] == (
        "https://www.sec.gov/Archives/edgar/data/320193/000032019324000123/aapl-20240928.htm"
    )
    assert data["filings"][2]["document_url"] is None
    assert isinstance(result.primitives[0], Filing)
    assert result.primitives[0].accession_number == "0000320193-24-000123"
    assert f"/blob/{REVISION}/sec/submissions/filings/part-00002.parquet" in result.source_urls[-1]


async def test_filing_history_filters_by_form_and_date_and_pages(
    adapter: PublicFilingsAdapter,
) -> None:
    old = await call_adapter(
        adapter, "filings.history", {"cik": "320193", "form": "10-k", "filed_to": "2010-12-31"}
    )
    assert [f["filing_date"] for f in old.data["filings"]] == ["2002-12-19"]
    window = await call_adapter(
        adapter,
        "filings.history",
        {"cik": "320193", "filed_from": "2024-05-01", "filed_to": "2024-08-31"},
    )
    assert window.data["total"] == 2
    second = await call_adapter(
        adapter, "filings.history", {"cik": "320193", "limit": 2, "offset": 4}
    )
    assert [f["filing_date"] for f in second.data["filings"]] == ["1994-01-26"]
    assert second.page is not None
    assert second.page.next_cursor is None


async def test_filing_history_for_unimported_cik_is_an_error_not_an_empty_list(
    adapter: PublicFilingsAdapter,
) -> None:
    with pytest.raises(ResourceNotFound, match="not evidence that none exist"):
        await call_adapter(adapter, "filings.history", {"cik": "789019"})


async def test_concept_facts_become_observations(adapter: PublicFilingsAdapter) -> None:
    result = await call_adapter(
        adapter,
        "financials.concept",
        {"cik": "320193", "concept": "AccountsPayableCurrent", "unit": "USD", "form": "10-K"},
    )
    data = result.data
    assert data["concept"] == {
        "cik": "0000320193",
        "entity_name": "Apple Inc.",
        "taxonomy": "us-gaap",
        "tag": "AccountsPayableCurrent",
        "label": "Accounts Payable, Current",
    }
    assert [f["value"] for f in data["facts"]] == [68960000000, 62611000000]
    assert data["facts"][0]["frame"] == "CY2024Q3I"
    assert data["coverage"]["newest_filed_date_in_snapshot"] == "2024-11-01"
    observation = result.primitives[0]
    assert isinstance(observation, Observation)
    assert observation.metric == "us-gaap:AccountsPayableCurrent"
    assert observation.value == 68960000000
    assert observation.unit == "USD"
    assert observation.identifiers["accession_number"] == "0000320193-24-000123"
    assert result.attribution == pf.ATTRIBUTION


async def test_concept_without_unit_filter_keeps_every_unit(adapter: PublicFilingsAdapter) -> None:
    result = await call_adapter(
        adapter, "financials.concept", {"cik": "320193", "concept": "AccountsPayableCurrent"}
    )
    assert {f["unit"] for f in result.data["facts"]} == {"USD", "shares"}


async def test_concept_missing_for_imported_cik_is_not_found(adapter: PublicFilingsAdapter) -> None:
    with pytest.raises(ResourceNotFound, match="has no us-gaap:Revenues facts"):
        await call_adapter(adapter, "financials.concept", {"cik": "320193", "concept": "Revenues"})
    with pytest.raises(ResourceNotFound, match="has no XBRL facts in this store"):
        await call_adapter(adapter, "financials.concept", {"cik": "789019", "concept": "Revenues"})


def narrow_facts(store_dir: Path) -> None:
    store = FilingsStore(store_dir / pf.STORE_FILE, create=True)
    store.replace_rows(
        "facts",
        320193,
        [FACTS[4]],
        scope={"tags": ["Liabilities"]},
        parts=["sec/companyfacts/facts/part-00052.parquet"],
    )
    store.close()


async def test_tag_filtered_import_cannot_be_mistaken_for_a_full_one(store_dir: Path) -> None:
    narrow_facts(store_dir)
    adapter = PublicFilingsAdapter(store_dir)
    with pytest.raises(ResourceNotFound, match="tag filter") as raised:
        await call_adapter(
            adapter, "financials.concept", {"cik": "320193", "concept": "AccountsPayableCurrent"}
        )
    assert raised.value.details == {"imported_tags": ["Liabilities"]}
    result = await call_adapter(
        adapter, "financials.concept", {"cik": "320193", "concept": "Liabilities"}
    )
    coverage = result.data["coverage"]
    assert coverage["complete"] is False
    assert coverage["imported_tags"] == ["Liabilities"]
    assert "not every fact" in coverage["scope"]
    assert coverage["facts_imported"] == 1


async def test_narrower_reimport_leaves_no_stale_full_results(store_dir: Path) -> None:
    adapter = PublicFilingsAdapter(store_dir)
    full = await call_adapter(
        adapter, "financials.concept", {"cik": "320193", "concept": "AccountsPayableCurrent"}
    )
    assert full.data["coverage"]["complete"] is True
    narrow_facts(store_dir)
    with pytest.raises(ResourceNotFound, match="tag filter"):
        await call_adapter(
            adapter, "financials.concept", {"cik": "320193", "concept": "AccountsPayableCurrent"}
        )


async def test_failed_replacement_keeps_the_previous_rows_and_record(store_dir: Path) -> None:
    store = FilingsStore(store_dir / pf.STORE_FILE, create=True)
    broken = {**FACTS[0], "taxonomy": None}  # taxonomy is NOT NULL
    with pytest.raises(sqlite3.IntegrityError):
        store.replace_rows("facts", 320193, [broken], scope={"tags": None}, parts=[])
    record = store.import_record(320193, "facts")
    store.close()
    assert record is not None
    assert record["rows"] == 5
    result = await call_adapter(
        PublicFilingsAdapter(store_dir),
        "financials.concept",
        {"cik": "320193", "concept": "AccountsPayableCurrent"},
    )
    assert result.data["total"] == 4


async def test_clear_import_forgets_rows_and_record(store_dir: Path) -> None:
    store = FilingsStore(store_dir / pf.STORE_FILE, create=True)
    store.clear_import("filings", 320193)
    store.close()
    with pytest.raises(ResourceNotFound, match="no filing history"):
        await call_adapter(PublicFilingsAdapter(store_dir), "filings.history", {"cik": "320193"})


async def test_rows_that_disagree_with_their_import_record_are_refused(store_dir: Path) -> None:
    raw = sqlite3.connect(store_dir / pf.STORE_FILE)
    with raw:
        raw.execute("DELETE FROM filings WHERE accession = ?", ("0000320193-24-000050",))
    raw.close()
    with pytest.raises(StoreError, match="inconsistent for CIK 320193 filings"):
        await call_adapter(PublicFilingsAdapter(store_dir), "filings.history", {"cik": "320193"})


def test_store_from_another_schema_version_is_refused(store_dir: Path) -> None:
    store = FilingsStore(store_dir / pf.STORE_FILE, create=True)
    store.set_meta("schema_version", 99)
    store.close()
    with pytest.raises(StoreError, match="incompatible version"):
        FilingsStore(store_dir / pf.STORE_FILE, create=False)


async def test_configuration_errors_name_the_setting_and_hide_local_paths(tmp_path: Path) -> None:
    for adapter in (PublicFilingsAdapter(None), PublicFilingsAdapter(tmp_path)):
        with pytest.raises(ProviderNotConfigured, match="PERGAMON_FILINGS_DIR") as raised:
            await call_adapter(adapter, "issuers.search", {"query": "apple"})
        assert str(tmp_path) not in raised.value.message
    with pytest.raises(ProviderNotConfigured) as missing:
        FilingsStore(tmp_path / "nope" / pf.STORE_FILE, create=False)
    assert str(tmp_path) not in missing.value.message


def test_module_declares_no_explicit_any() -> None:
    tree = ast.parse(Path(pf.__file__).read_text())
    named = [
        node
        for node in ast.walk(tree)
        if (isinstance(node, ast.Name) and node.id == "Any")
        or (isinstance(node, ast.alias) and node.name == "Any")
    ]
    assert named == []


def test_store_refuses_to_mix_dataset_revisions(store_dir: Path) -> None:
    store = FilingsStore(store_dir / pf.STORE_FILE, create=True)
    newer = SNAPSHOT.model_copy(update={"revision": "f" * 40})
    with pytest.raises(StoreError, match="Use a new --store"):
        store.bind(newer)
    store.close()


# --------------------------------------------------------------- importer

try:
    import pyarrow as pa
    import pyarrow.parquet as pq
except ImportError:  # the importer needs the optional pyarrow extra; the adapter does not
    pa = pq = None

requires_arrow = pytest.mark.skipif(pa is None, reason="needs the optional pyarrow extra")


def parquet_bytes(rows: list[dict[str, str]], columns: tuple[str, ...]) -> bytes:
    table = pa.table({name: [row.get(name, "") for row in rows] for name in columns})
    buffer = io.BytesIO()
    pq.write_table(table, buffer, compression="zstd")
    return buffer.getvalue()


def issuer_rows(*rows: dict[str, str]) -> bytes:
    return parquet_bytes(list(rows), ("cik", *pf.ISSUER_COLUMNS))


def other_filing(cik: str, accession: str) -> dict[str, str]:
    return {**filing(accession, "2020-01-02", "8-K"), "cik": cik}


def other_fact(cik: str) -> dict[str, str]:
    return {**fact("2020-12-31", "7", "0000000000-20-000001", "2021-02-01"), "cik": cik}


def build_files() -> dict[str, bytes]:
    return {
        "sec/submissions/companies/part-00051.parquet": issuer_rows(
            APPLE_ISSUER, {**HOSPITALITY_ISSUER, "name": "Pineapple Holdings", "cik": "0000000002"}
        ),
        "sec/submissions/companies/part-00077.parquet": issuer_rows(HOSPITALITY_ISSUER),
        # CIK 9 and 10 sort the other way round as text: the numeric range must still hold both.
        "sec/submissions/filings/part-00000.parquet": parquet_bytes(
            [other_filing("0000000009", "a-1"), other_filing("0000000010", "a-2"), *FILINGS[:3]],
            ("cik", *pf.FILING_COLUMNS),
        ),
        "sec/submissions/filings/part-00001.parquet": parquet_bytes(
            [*FILINGS[3:], other_filing("0000999999", "b-1")], ("cik", *pf.FILING_COLUMNS)
        ),
        "sec/companyfacts/facts/part-00000.parquet": parquet_bytes(
            [other_fact("9"), other_fact("10"), *FACTS[:2]], ("cik", *pf.FACT_COLUMNS)
        ),
        "sec/companyfacts/facts/part-00001.parquet": parquet_bytes(
            [*FACTS[2:], other_fact("999999")], ("cik", *pf.FACT_COLUMNS)
        ),
    }


FILES: dict[str, bytes] = {}


def hf_handler(requests: list[httpx.Request], *, redirect_host: str = "cdn.hf.co"):
    FILES.update(build_files())

    def handle(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        path = request.url.path
        if path == f"/api/datasets/{pf.DATASET_ID}":
            assert request.url.params.get_list("expand[]") == ["sha", "lastModified"]
            return httpx.Response(
                200, json={"sha": REVISION, "lastModified": "2026-11-09T01:40:29.000Z"}
            )
        tree = re.match(rf"/api/datasets/{pf.DATASET_ID}/tree/{REVISION}/(.+)$", path)
        if tree:
            return httpx.Response(
                200,
                json=[
                    {"type": "file", "path": name, "size": len(data)}
                    for name, data in sorted(FILES.items())
                    if name.startswith(tree.group(1) + "/")
                ],
            )
        resolve = re.match(rf"/datasets/{pf.DATASET_ID}/resolve/{REVISION}/(.+)$", path)
        if resolve and request.url.host == "huggingface.co":
            return httpx.Response(
                302, headers={"location": f"https://{redirect_host}/blob/{resolve.group(1)}"}
            )
        blob = re.match(r"/blob/(.+)$", path)
        if blob and request.url.host == redirect_host:
            data = FILES[blob.group(1)]
            spec = re.fullmatch(r"bytes=(\d*)-(\d*)", request.headers["range"])
            assert spec, request.headers["range"]
            if spec.group(1):
                first, last = int(spec.group(1)), min(int(spec.group(2)), len(data) - 1)
            else:
                first, last = max(0, len(data) - int(spec.group(2))), len(data) - 1
            return httpx.Response(
                206,
                content=data[first : last + 1],
                headers={"content-range": f"bytes {first}-{last}/{len(data)}"},
            )
        return httpx.Response(404)

    return handle


@pytest.fixture
def requests_seen() -> list[httpx.Request]:
    return []


def make_importer(
    tmp_path: Path,
    seen: list[httpx.Request],
    *,
    redirect_host: str = "cdn.hf.co",
    max_bytes: int = pf.DEFAULT_MAX_BYTES,
) -> FilingsImporter:
    if pa is None:
        pytest.skip("needs the optional pyarrow extra")
    handler = hf_handler(seen, redirect_host=redirect_host)
    client = httpx.Client(transport=httpx.MockTransport(handler))
    store = FilingsStore(tmp_path / pf.STORE_FILE, create=True)
    return FilingsImporter(store, SnapshotReader(client, max_bytes=max_bytes), workers=2)


@pytest.fixture
def importer(tmp_path: Path, requests_seen: list[httpx.Request]) -> FilingsImporter:
    return make_importer(tmp_path, requests_seen)


def test_snapshot_is_pinned_to_the_dataset_revision(importer: FilingsImporter) -> None:
    assert importer.snapshot.revision == REVISION
    assert importer.snapshot.last_modified == "2026-11-09T01:40:29.000Z"
    assert importer.store.snapshot().revision == REVISION


def test_index_uses_numeric_cik_ranges_not_text_order(importer: FilingsImporter) -> None:
    assert importer.ensure_index("filings") == 2
    assert importer.ensure_index("filings") == 0  # cached for this revision
    assert importer.store.parts_for("filings", 10) == ["sec/submissions/filings/part-00000.parquet"]
    assert importer.store.parts_for("filings", 320193) == [
        "sec/submissions/filings/part-00000.parquet",
        "sec/submissions/filings/part-00001.parquet",
    ]
    assert importer.store.parts_for("filings", 5_000_000) == []
    importer.ensure_index("facts")
    assert importer.store.parts_for("facts", 10) == ["sec/companyfacts/facts/part-00000.parquet"]


async def test_import_copies_one_cik_across_parts_and_the_adapter_reads_it(
    importer: FilingsImporter, tmp_path: Path
) -> None:
    issuers = importer.import_issuers(ciks=[320193])
    assert issuers["issuers"] == 1
    assert issuers["parts_scanned"] == 2
    filings = importer.import_filings(320193)
    assert filings["filings"] == 5
    assert filings["filings_parts"] == [
        "sec/submissions/filings/part-00000.parquet",
        "sec/submissions/filings/part-00001.parquet",
    ]
    facts = importer.import_facts(320193)
    assert facts["facts"] == 5
    importer.store.close()

    adapter = PublicFilingsAdapter(tmp_path)
    history = await call_adapter(adapter, "filings.history", {"cik": "320193", "form": "10-K"})
    assert [f["filing_date"] for f in history.data["filings"]] == ["2024-11-01", "2002-12-19"]


def test_import_tag_filter_is_recorded_as_scope(importer: FilingsImporter) -> None:
    result = importer.import_facts(320193, ["Liabilities"])
    assert result["facts"] == 1
    record = importer.store.import_record(320193, "facts")
    assert record is not None
    assert record["scope"] == {"tags": ["Liabilities"]}


async def test_narrower_import_replaces_the_full_copy_and_a_miss_clears_it(
    importer: FilingsImporter, tmp_path: Path
) -> None:
    importer.import_issuers(ciks=[320193])
    assert importer.import_facts(320193)["facts"] == 5
    assert importer.import_facts(320193, ["Liabilities"])["facts"] == 1
    record = importer.store.import_record(320193, "facts")
    assert record is not None
    assert record["rows"] == 1
    assert record["scope"] == {"tags": ["Liabilities"]}
    assert importer.import_facts(320193, ["NoSuchTag"])["facts"] == 0
    assert importer.store.import_record(320193, "facts") is None
    importer.store.close()
    with pytest.raises(ResourceNotFound, match="no XBRL facts"):
        await call_adapter(
            PublicFilingsAdapter(tmp_path),
            "financials.concept",
            {"cik": "320193", "concept": "Liabilities"},
        )


def test_import_issuers_by_name_matches_substring_case_insensitively(
    importer: FilingsImporter,
) -> None:
    result = importer.import_issuers(names=["APPLE"])
    # substring match: "Pineapple Holdings" contains "apple" and is imported too
    assert result["found_ciks"] == [2, 320193, 1418121]
    again = importer.import_issuers(names=["APPLE"])
    assert again["issuers"] == 3
    scopes = importer.store.meta("issuer_scopes")
    assert scopes == [{"ciks": [], "names": ["APPLE"], "parts_scanned": 2, "issuers": 3}]


def test_unknown_cik_imports_nothing_and_says_so(importer: FilingsImporter) -> None:
    assert importer.import_filings(42)["filings"] == 0
    assert importer.import_facts(42)["facts"] == 0
    assert importer.store.import_record(42, "filings") is None


def test_import_reads_ranges_not_whole_files_and_never_sec_gov(
    importer: FilingsImporter, requests_seen: list[httpx.Request]
) -> None:
    importer.import_filings(320193)
    hosts = {request.url.host for request in requests_seen}
    assert hosts <= {"huggingface.co", "cdn.hf.co"}
    assert importer.reader.bytes < sum(len(data) for data in FILES.values()) * 3
    assert all(r.headers.get("range") for r in requests_seen if r.url.host == "cdn.hf.co")


def test_redirect_to_another_host_is_refused(tmp_path: Path) -> None:
    seen: list[httpx.Request] = []
    importer = make_importer(tmp_path, seen, redirect_host="evil.example")
    with pytest.raises(UpstreamError, match="Refusing to read from evil.example"):
        importer.import_filings(320193)
    assert not any(r.url.host == "evil.example" for r in seen)


def test_transfer_budget_stops_the_import(tmp_path: Path) -> None:
    importer = make_importer(tmp_path, [], max_bytes=1000)
    with pytest.raises(ImportBudgetExceeded):
        importer.import_filings(320193)


def test_cli_show_and_argument_errors(
    importer: FilingsImporter, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    importer.import_issuers(ciks=[320193])
    importer.store.close()
    assert pf.main(["show", "--store", str(tmp_path)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["rows"]["issuers"] == 1
    assert summary["snapshot"]["revision"] == REVISION
    with pytest.raises(SystemExit):
        pf.main(["import", "--store", str(tmp_path)])
    assert pf.main(["show", "--store", str(tmp_path / "missing")]) == 1
    assert "No filings store" in capsys.readouterr().err


def test_records_preserve_snapshot_scope_and_cutoff(store_dir: Path) -> None:
    from fastapi.testclient import TestClient

    from pergamon.app import create_app
    from pergamon.config import Settings

    options = {"cik": "320193"}
    with TestClient(create_app(Settings.model_construct(filings_dir=store_dir))) as client:
        result = client.post(
            "/v1/records",
            json={
                "calls": [
                    {"provider": "edgar-snapshot", "capability": key, "options": params}
                    for key, params in [
                        ("issuers.search", options),
                        ("filings.history", options),
                        ("financials.concept", {**options, "concept": "AccountsPayableCurrent",
                                                "unit": "USD"}),
                    ]
                ]
            },
        ).json()
    assert result["status"] == "complete"
    issuer, filings, facts = result["sources"]
    assert issuer["records"][0]["facts"]["snapshot_revision"] == REVISION
    for source in (filings, facts):
        assert "2024-11-01" in source["limitations"]
        assert REVISION in source["limitations"]
        assert "No live SEC check" in source["limitations"]
        assert source["records"]


def test_refreshed_store_takes_precedence_over_gateway_cache(store_dir: Path) -> None:
    from fastapi.testclient import TestClient

    from pergamon.app import create_app
    from pergamon.config import Settings

    call = {
        "provider": "edgar-snapshot",
        "capability": "financials.concept",
        "options": {
            "cik": "320193",
            "concept": "AccountsPayableCurrent",
            "unit": "USD",
            "form": "10-K",
        },
        "cache_ttl_seconds": 300,
    }
    with TestClient(create_app(Settings.model_construct(filings_dir=store_dir))) as client:
        initial = client.post("/v1/records", json={"calls": [call]}).json()
        assert initial["record_count"] == 2
        narrow_facts(store_dir)
        refreshed = client.post("/v1/records", json={"calls": [call]}).json()
        assert refreshed["record_count"] == 0
        assert "tag filter" in refreshed["sources"][0]["error"]["message"]


def test_cli_releases_store_on_revision_conflict(
    store_dir: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    current = SNAPSHOT.model_copy(update={"revision": "a" * 40})
    monkeypatch.setattr(SnapshotReader, "snapshot", lambda self: current)
    closed: list[FilingsStore] = []
    original = FilingsStore.close

    def record_close(store: FilingsStore) -> None:
        original(store)
        closed.append(store)

    monkeypatch.setattr(FilingsStore, "close", record_close)
    assert pf.main(["import", "--store", str(store_dir), "--cik", "320193"]) == 1
    assert "Use a new --store" in capsys.readouterr().err
    assert len(closed) == 1
    with pytest.raises(sqlite3.ProgrammingError, match="closed"):
        closed[0].summary()


def test_issuer_and_measure_workflows_share_the_pinned_local_import(store_dir, settings):
    from fastapi.testclient import TestClient

    from pergamon.app import create_app

    def offline(request):
        pytest.fail("Snapshot requests must read the local store")

    settings.filings_dir = store_dir
    app = create_app(settings, http_transport=httpx.MockTransport(offline), resolve_dns=False)
    inputs = {"source": "edgar-snapshot", "cik": "320193"}
    with TestClient(app) as api:
        profile = (
            api.post("/v1/workflows/run", json={"workflow": "company", "inputs": inputs})
            .raise_for_status()
            .json()
        )
        assert profile["status"] == "complete" and len(profile["rows"]) == len(FILINGS) + 1
        for row in profile["rows"][1:]:
            assert row["links"]["issuer"]["status"] == "match"
            assert row["fields"]["identifiers"]["value"]["cik"] == "0000320193"
        table = (
            api.post(
                "/v1/workflows/run",
                json={
                    "workflow": "financials",
                    "inputs": {
                        **inputs,
                        "concept": "AccountsPayableCurrent",
                        "unit": "USD",
                        "form": "10-K",
                    },
                },
            )
            .raise_for_status()
            .json()
        )
        assert table["status"] == "complete"
        assert [r["fields"]["value"]["value"] for r in table["rows"]] == [
            68_960_000_000,
            62_611_000_000,
        ]
        for row in table["rows"]:
            assert row["fields"]["issuer.title"]["source"] == 0
            assert row["fields"]["value"]["source"] == 1
            assert row["fields"]["dimensions"]["value"]["form"] == "10-K"
            assert row["fields"]["unit"]["value"] == "USD"
