"""Typed SEC specialist operations: company search, XBRL concept facts, older filings.

Three keyless SEC endpoints, each parsed into explicit primitives:

- `company_tickers.json` maps tickers and company names to CIKs (Organization).
- `api/xbrl/companyconcept` lists every reported fact for one concept (Observation).
- `submissions/CIK##########-submissions-NNN.json` pages hold filings older than the
  `filings.recent` block. A page is fetched only when the same CIK's current
  submissions feed names it (Filing).

Everything here is pure parsing and validation. The adapter owns the HTTP calls.
"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, JsonValue, field_validator

from pergamon.errors import ResourceNotFound, UpstreamError
from pergamon.primitive_utils import as_dict, as_list, number_value, parse_datetime, primitive_id
from pergamon.primitive_utils import text_value as _text
from pergamon.primitives import Filing, Observation, Organization
from pergamon.sec_filings import (
    filing_index_url,
    filing_primitive,
    older_submission_files,
    recent_filing_rows,
)

SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_ROOT = "https://data.sec.gov/submissions"
SEC_CONCEPT_ROOT = "https://data.sec.gov/api/xbrl/companyconcept"

SUBMISSIONS_FILE_PATTERN = r"^CIK\d{10}-submissions-\d{3}\.json$"
_SUBMISSIONS_FILE = re.compile(SUBMISSIONS_FILE_PATTERN)

Taxonomy = Literal["us-gaap", "ifrs-full", "dei", "srt"]


def _normalize_form(value: str | None) -> str | None:
    if value is None:
        return None
    normalized = " ".join(value.split()).upper()
    return normalized or None


class SECCompanySearchOptions(BaseModel):
    query: str = Field(
        min_length=1,
        max_length=120,
        description="Company name, name fragment or ticker (e.g. 'Apple' or 'AAPL').",
    )
    limit: int = Field(default=10, ge=1, le=50)
    offset: int = Field(default=0, ge=0, le=1_000)


class SECConceptOptions(BaseModel):
    cik: str = Field(
        pattern=r"^\d{1,10}$",
        description="Numeric CIK, with or without leading zeros (e.g. 320193).",
    )
    taxonomy: Taxonomy = Field(
        default="us-gaap", description="XBRL taxonomy that defines the concept."
    )
    concept: str = Field(
        pattern=r"^[A-Za-z][A-Za-z0-9_]{0,199}$",
        description="XBRL concept name, e.g. AccountsPayableCurrent.",
    )
    unit: str = Field(
        pattern=r"^[A-Za-z0-9_./-]{1,60}$",
        description="Reporting unit as listed by SEC, e.g. USD or shares.",
    )
    form: str | None = Field(
        default=None,
        max_length=40,
        description="Exact SEC form type of the filing that reported the fact, e.g. 10-K.",
    )
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("cik")
    @classmethod
    def _pad_cik(cls, value: str) -> str:
        return value.zfill(10)

    @field_validator("form")
    @classmethod
    def _normalize_form(cls, value: str | None) -> str | None:
        return _normalize_form(value)


class SECFilingsHistoryOptions(BaseModel):
    identifier: str = Field(
        min_length=1,
        max_length=80,
        description="Ticker (e.g. AAPL) or numeric CIK (e.g. 0000320193).",
    )
    file: str | None = Field(
        default=None,
        pattern=SUBMISSIONS_FILE_PATTERN,
        description=(
            "Older submissions file named by this company's current feed, e.g. "
            "CIK0000320193-submissions-001.json. Omit for the newest older file."
        ),
    )
    form: str | None = Field(
        default=None,
        max_length=40,
        description="Exact SEC form type, e.g. 10-K. Omit to include every form.",
    )
    limit: int = Field(default=50, ge=1, le=200)
    offset: int = Field(default=0, ge=0, le=10_000)

    @field_validator("form")
    @classmethod
    def _normalize_form(cls, value: str | None) -> str | None:
        return _normalize_form(value)


# ---------------------------------------------------------------- companies.search


def _fold(value: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", value.casefold()).split())


def company_list(ticker_map: dict[str, JsonValue]) -> tuple[list[tuple[str, str, str]], int]:
    """Read `company_tickers.json` as (CIK, name, ticker), and count unreadable entries.

    The file always lists thousands of companies, so a file with none is unreadable.
    """
    companies: list[tuple[str, str, str]] = []
    for entry in ticker_map.values():
        record = as_dict(entry) or {}
        cik_value = record.get("cik_str")
        name = _text(record.get("title"))
        ticker = _text(record.get("ticker"))
        if isinstance(cik_value, bool) or not isinstance(cik_value, int):
            continue
        if name and ticker:
            companies.append((str(cik_value).zfill(10), name, ticker))
    if not companies:
        raise UpstreamError(
            "The SEC company list could not be read, so this is not evidence that the company "
            "is not listed"
        )
    return companies, len(ticker_map) - len(companies)


def search_companies(
    companies: list[tuple[str, str, str]], query: str
) -> list[dict[str, JsonValue]]:
    """Match a ticker or name against the entries of `company_list`, one row per CIK.

    Share classes of one registrant appear as several entries with the same CIK; they
    are merged first so every ticker of a matched company is listed. Ranking: exact
    ticker, exact name, name prefix, then every query word present in the name.
    """
    folded_query = _fold(query)
    ticker_query = query.strip().upper()
    if not folded_query:
        return []
    query_words = folded_query.split()
    registrants: dict[str, tuple[str, list[str]]] = {}
    for cik, name, ticker in companies:
        _, tickers = registrants.setdefault(cik, (name, []))
        if ticker not in tickers:
            tickers.append(ticker)
    ranked: list[tuple[int, str, str, dict[str, JsonValue]]] = []
    for cik, (name, tickers) in registrants.items():
        folded_name = _fold(name)
        if any(ticker.upper() == ticker_query for ticker in tickers):
            rank, match = 0, "ticker"
        elif folded_name == folded_query:
            rank, match = 1, "name_exact"
        elif folded_name.startswith(folded_query):
            rank, match = 2, "name_prefix"
        elif all(word in folded_name.split() for word in query_words):
            rank, match = 3, "name_words"
        else:
            continue
        row: dict[str, JsonValue] = {
            "cik": cik,
            "name": name,
            "tickers": list(tickers),
            "match": match,
        }
        ranked.append((rank, folded_name, cik, row))
    ranked.sort(key=lambda item: item[:3])
    return [item[3] for item in ranked]


def organization_primitive(provider: str, row: dict[str, JsonValue]) -> Organization:
    cik = _text(row.get("cik")) or ""
    name = _text(row.get("name")) or "SEC registrant"
    raw_tickers = as_list(row.get("tickers")) or []
    tickers = [ticker for ticker in (_text(item) for item in raw_tickers) if ticker]
    identifiers = {"cik": cik}
    if tickers:
        identifiers["ticker"] = tickers[0]
    match = _text(row.get("match"))
    return Organization(
        id=primitive_id(provider, cik),
        provider=provider,
        title=name,
        summary=(f"{name}, CIK {cik}" + (f", tickers {', '.join(tickers)}" if tickers else "")),
        identifiers=identifiers,
        labels=tickers,
        name=name,
        legal_name=name,
        attributes={"match": match, "tickers": list(tickers)},
    )


# -------------------------------------------------------------- financials.concept


def _fact_row(fact: dict[str, JsonValue], *, cik: str) -> dict[str, JsonValue] | None:
    """Normalize one fact. Facts without a numeric value or period end are unusable."""
    value = fact.get("val")
    if isinstance(value, bool) or number_value(value) is None:
        return None
    end = _text(fact.get("end"))
    if end is None or parse_datetime(end) is None:
        return None
    accession = _text(fact.get("accn"))
    fiscal_year = fact.get("fy")
    row: dict[str, JsonValue] = {
        "value": value,
        "start": _text(fact.get("start")),
        "end": end,
        "filing_fiscal_year": fiscal_year if isinstance(fiscal_year, int) else None,
        "filing_fiscal_period": _text(fact.get("fp")),
        "form": _text(fact.get("form")),
        "filed": _text(fact.get("filed")),
        "accession_number": accession,
        "frame": _text(fact.get("frame")),
        "filing_index_url": filing_index_url(cik, accession) if accession else None,
    }
    return row


def _fact_sort_key(row: dict[str, JsonValue]) -> tuple[str, str, str, str]:
    def part(key: str) -> str:
        value = row.get(key)
        return value if isinstance(value, str) else ""

    return (part("end"), part("filed"), part("accession_number"), part("start"))


class ConceptFacts(BaseModel):
    """Parsed `companyconcept` payload for one unit, newest period first."""

    cik: str
    entity_name: str
    taxonomy: str
    concept: str
    label: str | None
    description: str | None
    unit: str
    available_units: list[str]
    facts: list[dict[str, JsonValue]]
    unusable_fact_count: int


def parse_concept(
    payload: dict[str, JsonValue], *, cik: str, taxonomy: str, concept: str, unit: str
) -> ConceptFacts:
    """Validate that the response is the requested concept, then select one unit.

    A response for another company or tag is an upstream fault, not an empty result.
    So is a unit whose facts are all unreadable.
    A unit the company never reported raises ResourceNotFound listing the units it did.
    """
    reported_cik = payload.get("cik")
    if isinstance(reported_cik, bool) or not isinstance(reported_cik, (int, str)):
        raise UpstreamError("SEC concept response has no CIK")
    if str(reported_cik).zfill(10) != cik:
        raise UpstreamError(f"SEC concept response is for CIK {reported_cik}, not {cik}")
    if payload.get("taxonomy") != taxonomy or payload.get("tag") != concept:
        raise UpstreamError(
            f"SEC concept response is for {payload.get('taxonomy')}:{payload.get('tag')}, "
            f"not {taxonomy}:{concept}"
        )
    units = as_dict(payload.get("units"))
    if units is None:
        raise UpstreamError("SEC concept response has no units object")
    available = sorted(units)
    if unit not in units:
        raise ResourceNotFound(
            f"SEC concept {taxonomy}:{concept} has no unit {unit} for CIK {cik}",
            details={"available_units": list(available)},
        )
    entries = as_list(units[unit])
    if entries is None:
        raise UpstreamError(
            f"SEC concept {taxonomy}:{concept} has no list of facts for {unit}. The answer could "
            "not be read, so it is not evidence that nothing was reported"
        )
    facts: list[dict[str, JsonValue]] = []
    unusable = 0
    seen: set[tuple[str, ...]] = set()
    for entry in entries:
        fact = as_dict(entry)
        row = _fact_row(fact, cik=cik) if fact is not None else None
        if row is None:
            unusable += 1
            continue
        key = tuple(
            value if isinstance(value, str) else str(value)
            for value in (
                row["value"],
                row["start"],
                row["end"],
                row["form"],
                row["accession_number"],
                row["filing_fiscal_period"],
            )
        )
        if key in seen:
            continue
        seen.add(key)
        facts.append(row)
    if entries and not facts:
        raise UpstreamError(
            f"SEC facts for {taxonomy}:{concept} could not be read, so this is not evidence that "
            "nothing was reported"
        )
    facts.sort(key=_fact_sort_key, reverse=True)
    return ConceptFacts(
        cik=cik,
        entity_name=_text(payload.get("entityName")) or "SEC registrant",
        taxonomy=taxonomy,
        concept=concept,
        label=_text(payload.get("label")),
        description=_text(payload.get("description")),
        unit=unit,
        available_units=available,
        facts=facts,
        unusable_fact_count=unusable,
    )


def observation_primitive(
    provider: str, concept: ConceptFacts, row: dict[str, JsonValue]
) -> Observation:
    metric = f"{concept.taxonomy}:{concept.concept}"
    accession = _text(row.get("accession_number"))
    end = _text(row.get("end"))
    start = _text(row.get("start"))
    form = _text(row.get("form"))
    filed = _text(row.get("filed"))
    identifiers = {"cik": concept.cik, "concept": metric}
    if accession:
        identifiers["accession_number"] = accession
    dimensions: dict[str, JsonValue] = {
        key: value
        for key, value in {
            "start": start,
            "end": end,
            "filing_fiscal_year": row.get("filing_fiscal_year"),
            "filing_fiscal_period": row.get("filing_fiscal_period"),
            "form": form,
            "filed": filed,
            "accession_number": accession,
            "frame": row.get("frame"),
        }.items()
        if value is not None
    }
    subject = concept.label or concept.concept
    return Observation(
        id=primitive_id(provider, "fact", concept.cik, metric, concept.unit, start, end, accession),
        provider=provider,
        title=f"{concept.entity_name} {subject}",
        summary=(
            f"{concept.entity_name} {subject}: {row.get('value')} {concept.unit}"
            f" for period ending {end}" + (f", reported in {form}" if form else "")
        ),
        url=_text(row.get("filing_index_url")),
        identifiers=identifiers,
        labels=[form] if form else [],
        published_at=parse_datetime(filed),
        attributes=dict(row),
        metric=metric,
        value=row["value"],
        unit=concept.unit,
        observed_at=parse_datetime(end),
        dimensions=dimensions,
    )


# ----------------------------------------------------------------- filings.history


def older_file_listing(
    payload: dict[str, JsonValue],
) -> tuple[list[dict[str, JsonValue]], int]:
    """Describe the older submission files named by a current submissions feed.

    Newest coverage first. Entries whose name is not a plain SEC submissions file name
    are dropped so the adapter can never be steered to another path, and counted.
    """
    files = older_submission_files(payload)
    if files is None:
        raise UpstreamError(
            "SEC submissions have no list of older files. The answer could not be read, so it is "
            "not evidence that none exist"
        )
    listing: list[dict[str, JsonValue]] = []
    for item in files:
        entry = as_dict(item) or {}
        name = _text(entry.get("name"))
        if name is None or _SUBMISSIONS_FILE.fullmatch(name) is None:
            continue
        count = entry.get("filingCount")
        listing.append(
            {
                "name": name,
                "filing_from": _text(entry.get("filingFrom")),
                "filing_to": _text(entry.get("filingTo")),
                "filing_count": count if isinstance(count, int) else None,
                "url": f"{SEC_SUBMISSIONS_ROOT}/{name}",
            }
        )
    if files and not listing:
        raise UpstreamError(
            "SEC lists older submissions files under names that could not be read, so this is not "
            "evidence that none exist"
        )
    listing.sort(key=lambda item: str(item["filing_to"] or ""), reverse=True)
    return listing, len(files) - len(listing)


def select_older_file(
    listing: list[dict[str, JsonValue]], requested: str | None, *, cik: str
) -> tuple[dict[str, JsonValue], dict[str, JsonValue] | None]:
    """Return the chosen file and the one after it, only from the discovered listing."""
    if not listing:
        raise ResourceNotFound(f"SEC CIK {cik} has no older submissions files")
    names = [str(item["name"]) for item in listing]
    if requested is None:
        index = 0
    elif requested in names:
        index = names.index(requested)
    else:
        raise ResourceNotFound(
            f"{requested} is not an older submissions file listed for CIK {cik}",
            details={"available_files": list(names)},
        )
    following = listing[index + 1] if index + 1 < len(listing) else None
    return listing[index], following


def older_filing_rows(
    page: dict[str, JsonValue], *, cik: str, entity_name: str | None
) -> tuple[list[dict[str, JsonValue]], int]:
    """Rows from an older submissions file, newest first, and the count of skipped ones.

    The file holds the same parallel arrays as `filings.recent`, at its top level.
    """
    if as_list(page.get("accessionNumber")) is None:
        raise UpstreamError("SEC older submissions file has no accessionNumber column")
    wrapped: dict[str, JsonValue] = {"name": entity_name, "filings": {"recent": page}}
    return recent_filing_rows(wrapped, cik=cik, entity_name=entity_name)


def older_filing_primitives(
    provider: str, rows: list[dict[str, JsonValue]], *, tickers: list[str]
) -> list[Filing]:
    return [filing_primitive(provider, row, tickers=tickers) for row in rows]
