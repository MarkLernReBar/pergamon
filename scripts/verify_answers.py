"""Opt-in end-to-end public-data field accuracy suite over real compact MCP stdio.

Runs a curated set of realistic research tasks through the shipped MCP client
libraries against a real ``python -m pergamon mcp --compact`` server, then checks
actual answer fields — public identifiers, externally knowable values and URLs —
not just counts or status. Includes honest absence and mixed-failure cases.
Writes a durable JSON summary with tasks, answers, checked fields, errors, tool
counts and timings. Purely public and keyless; the SEC task only runs when
PERGAMON_CONTACT_EMAIL is already set in the environment.

Usage: uv run python scripts/verify_answers.py --output docs/field-accuracy.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Protocol

from mcp import ClientSession
from pydantic import JsonValue, ValidationError

from pergamon.research import Evidence, Record, SourceResult

REPO = Path(__file__).resolve().parents[1]
SERVER_ARGS = ["-m", "pergamon", "mcp", "--compact"]

DOI = "10.1038/nature12373"


class CheckFailure(AssertionError):
    """Raised when a checked field is wrong; already-checked fields stay recorded."""


@dataclass
class FieldCheck:
    description: str
    expected: object
    actual: object
    ok: bool


class Recorder:
    """Collects field checks and observed answers for one task."""

    def __init__(self) -> None:
        self.checks: list[FieldCheck] = []
        self.answers: dict[str, JsonValue] = {}

    def record_answer(self, key: str, value: JsonValue) -> None:
        self.answers[key] = value

    def expect_true(self, description: str, condition: bool, detail: object) -> None:
        self.checks.append(FieldCheck(description, True, condition, bool(condition)))
        if not condition:
            raise CheckFailure(f"{description}: {detail!r}")

    def expect_equal(self, description: str, expected: object, actual: object) -> None:
        self.checks.append(FieldCheck(description, expected, actual, expected == actual))
        if expected != actual:
            raise CheckFailure(f"{description}: expected {expected!r}, got {actual!r}")


class Reader(Protocol):
    """What task logic needs from a client: read_records and research."""

    async def read(self, calls: list[dict[str, JsonValue]], limit: int = 3) -> Evidence: ...

    async def research(self, topic: str, query: str, providers: list[str]) -> Evidence: ...


def ok_source(recorder: Recorder, evidence: Evidence, *, index: int = 0) -> SourceResult:
    """One healthy source with provenance and clean compact records."""
    source = evidence.sources[index]
    recorder.expect_equal(f"source[{index}] status", "ok", source.status)
    recorder.expect_true(f"source[{index}] returned records", bool(source.records), source.records)
    provenance = source.provenance
    recorder.expect_true(f"source[{index}] has provenance", provenance is not None, provenance)
    assert provenance is not None
    recorder.expect_true(
        f"source[{index}] attribution present", bool(provenance.attribution), provenance.attribution
    )
    recorder.expect_true(
        f"source[{index}] license present", bool(provenance.license), provenance.license
    )
    recorder.expect_true(
        f"source[{index}] source_urls present",
        bool(provenance.source_urls),
        provenance.source_urls,
    )
    recorder.expect_true(
        f"source[{index}] no api_key in URLs",
        all("api_key=" not in url for url in provenance.source_urls),
        provenance.source_urls,
    )
    recorder.expect_true(
        f"source[{index}] records carry title/id and no raw attributes",
        all(item.title and item.id and "attributes" not in item.facts for item in source.records),
        [(item.id, item.title, sorted(item.facts)) for item in source.records],
    )
    return source


def expect_not_found(recorder: Recorder, source: SourceResult) -> None:
    """An honest absence: clean not_found error, zero records, no success shape."""
    recorder.expect_equal("absent source status", "error", source.status)
    recorder.expect_true("absent source has no records", not source.records, source.records)
    error = source.error
    recorder.expect_true("absent source reports an error", error is not None, error)
    assert error is not None
    recorder.expect_equal("absence error code", "not_found", error.code)
    recorder.expect_true("absence error message nonempty", bool(error.message), error.message)


def _find(
    recorder: Recorder,
    records: list[Record],
    description: str,
    predicate: Callable[[Record], bool],
) -> Record:
    matches = [record for record in records if predicate(record)]
    recorder.expect_true(f"found record with {description}", bool(matches), [r.id for r in records])
    return matches[0]


def _text(facts: dict[str, JsonValue], key: str) -> str:
    value = facts.get(key)
    return value if isinstance(value, str) else ""


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


# --- task logic (pure over Reader/Recorder so tests can run it offline) ---------


async def task_papers_doi_dedup(reader: Reader, recorder: Recorder) -> None:
    """Same paper seen through two providers deduplicates to one canonical DOI."""
    evidence = await reader.research("papers", f"https://doi.org/{DOI}", ["crossref", "europepmc"])
    recorder.expect_equal("evidence status", "complete", evidence.status)
    groups = {doi.casefold(): ids for doi, ids in evidence.shared_dois.items()}
    recorder.expect_true(
        "shared_dois groups the paper DOI across providers",
        len(groups.get(DOI, [])) >= 2,
        evidence.shared_dois,
    )
    record_ids = groups.get(DOI, [])
    providers = {record_id.split(":", 1)[0] for record_id in record_ids}
    recorder.expect_equal("dedup providers", {"crossref", "europepmc"}, providers)
    for source in evidence.sources:
        for item in source.records:
            recorder.expect_equal(
                f"{source.call.provider} record DOI",
                DOI,
                item.identifiers.get("doi", "").lower(),
            )
            recorder.expect_true(
                f"{source.call.provider} title mentions thermometry",
                "thermometry" in item.title.lower(),
                item.title,
            )
    recorder.record_answer("doi", DOI)
    recorder.record_answer(
        "titles", {s.call.provider: [item.title for item in s.records] for s in evidence.sources}
    )
    recorder.record_answer("deduplicated_record_ids", {DOI: record_ids})


async def task_nonprofit_us_sierra_club(reader: Reader, recorder: Recorder) -> None:
    """ProPublica Nonprofit Explorer: find Sierra Club by name, then read by EIN."""
    search = await reader.read(
        [
            {
                "provider": "propublica-nonprofits",
                "capability": "organizations.search",
                "options": {"query": "Sierra Club", "state": "CA"},
            }
        ]
    )
    source = ok_source(recorder, search)
    hit = _find(
        recorder,
        source.records,
        "EIN 94-1153307",
        lambda item: item.identifiers.get("ein") == "94-1153307",
    )
    recorder.expect_equal("Sierra Club title", "Sierra Club", hit.title)
    detail = await reader.read(
        [
            {
                "provider": "propublica-nonprofits",
                "capability": "organizations.get",
                "options": {"ein": "941153307"},
            }
        ]
    )
    org = ok_source(recorder, detail).records[0]
    recorder.expect_true(
        "detail title is Sierra Club", "sierra club" in org.title.lower(), org.title
    )
    recorder.expect_equal("detail EIN identifier", "94-1153307", org.identifiers.get("ein"))
    nature = await reader.read(
        [
            {
                "provider": "propublica-nonprofits",
                "capability": "organizations.get",
                "options": {"ein": "530242652"},
            }
        ]
    )
    conservancy = ok_source(recorder, nature).records[0]
    recorder.expect_true(
        "EIN 53-0242652 is The Nature Conservancy",
        "nature conservancy" in conservancy.title.lower(),
        conservancy.title,
    )
    recorder.expect_equal(
        "Nature Conservancy IRS subsection (501(c)(3))",
        "3",
        conservancy.identifiers.get("irs_subsection"),
    )
    recorder.record_answer(
        "sierra_club", {"ein": "94-1153307", "id": hit.id, "detail_title": org.title}
    )
    recorder.record_answer(
        "nature_conservancy",
        {
            "ein": "53-0242652",
            "title": conservancy.title,
            "url": conservancy.url,
            "irs_subsection": conservancy.identifiers.get("irs_subsection"),
        },
    )


async def task_charity_uk_rspb(reader: Reader, recorder: Recorder) -> None:
    """UK Charity Commission register: RSPB identity fields."""
    evidence = await reader.read(
        [
            {
                "provider": "uk-findthatcharity",
                "capability": "organizations.get",
                "options": {"orgid": "GB-CHC-207076"},
            }
        ]
    )
    org = ok_source(recorder, evidence).records[0]
    expected_name = "ROYAL SOCIETY FOR THE PROTECTION OF BIRDS"
    recorder.expect_equal("RSPB registered name", expected_name, org.title)
    recorder.expect_equal("charity number", "207076", org.identifiers.get("charity_number"))
    recorder.expect_equal("registration status", "active", _text(org.facts, "status"))
    recorder.expect_true(
        "official website", "rspb.org.uk" in _text(org.facts, "website"), org.facts.get("website")
    )
    recorder.expect_true(
        "company number present", bool(org.identifiers.get("company_number")), org.identifiers
    )
    recorder.expect_true(
        "registration date is a date",
        len(_text(org.facts, "registration_date")) == 10,
        org.facts.get("registration_date"),
    )
    recorder.record_answer(
        "rspb",
        {
            "title": org.title,
            "charity_number": org.identifiers.get("charity_number"),
            "company_number": org.identifiers.get("company_number"),
            "url": org.url,
        },
    )


async def task_company_lei_disambiguation(reader: Reader, recorder: Recorder) -> None:
    """GLEIF registry: distinct LEIs for same-family names, then resolve one by LEI."""
    search = await reader.read(
        [
            {
                "provider": "gleif",
                "capability": "lei-records.search",
                "options": {"query": "Siemens Advanta Solutions", "limit": 5},
            }
        ]
    )
    source = ok_source(recorder, search)
    leis = [item.identifiers.get("lei", "") for item in source.records]
    recorder.expect_true("all LEIs are 20 characters", all(len(lei) == 20 for lei in leis), leis)
    recorder.expect_true("LEIs are distinct entities", len(set(leis)) == len(leis), leis)
    hit = _find(
        recorder,
        source.records,
        "legal name Siemens Advanta Solutions GmbH",
        lambda item: item.title == "Siemens Advanta Solutions GmbH",
    )
    lei = hit.identifiers["lei"]
    detail = await reader.read(
        [{"provider": "gleif", "capability": "lei-records.get", "options": {"lei": lei}}]
    )
    resolved = ok_source(recorder, detail).records[0]
    recorder.expect_equal("LEI resolves to the same entity", hit.title, resolved.title)
    recorder.expect_equal("resolved LEI identifier", lei, resolved.identifiers.get("lei"))
    recorder.expect_equal("jurisdiction Germany", "DE", _text(resolved.facts, "jurisdiction"))
    recorder.expect_true(
        "entity status ACTIVE", "ACTIVE" in resolved.facts.get("labels", []), resolved.facts
    )
    recorder.record_answer("gleif", {"lei": lei, "title": resolved.title, "url": resolved.url})


async def task_company_vat_vies(reader: Reader, recorder: Recorder) -> None:
    """EU VIES: Google Ireland's VAT number is registered and valid."""
    evidence = await reader.read(
        [
            {
                "provider": "eu-vies",
                "capability": "companies.vat_check",
                "options": {"country_code": "IE", "vat_number": "6388047V"},
            }
        ]
    )
    org = ok_source(recorder, evidence).records[0]
    recorder.expect_equal("trader name", "GOOGLE IRELAND LIMITED", org.title)
    recorder.expect_equal("VAT identifier round-trip", "IE6388047V", org.identifiers.get("vat"))
    recorder.expect_equal("VIES status", "valid", _text(org.facts, "status"))
    recorder.expect_true(
        "Irish address", "DUBLIN" in _text(org.facts, "headquarters").upper(), org.facts
    )
    recorder.record_answer("vies", {"name": org.title, "vat": org.identifiers.get("vat")})


async def task_company_cnpj_brasil(reader: Reader, recorder: Recorder) -> None:
    """Brazilian company registry: CNPJ 00.000.000/0001-91 is Banco do Brasil."""
    evidence = await reader.read(
        [
            {
                "provider": "brasilapi",
                "capability": "companies.get",
                "options": {"cnpj": "00000000000191"},
            }
        ]
    )
    org = ok_source(recorder, evidence).records[0]
    recorder.expect_equal("company name", "BANCO DO BRASIL SA", org.title)
    recorder.expect_equal("CNPJ round-trip", "00000000000191", org.identifiers.get("cnpj"))
    recorder.expect_equal("registry status", "ATIVA", _text(org.facts, "status"))
    recorder.expect_equal("jurisdiction", "BR", _text(org.facts, "jurisdiction"))
    recorder.record_answer("brasilapi", {"title": org.title, "cnpj": org.identifiers.get("cnpj")})


async def task_museum_monet(reader: Reader, recorder: Recorder) -> None:
    """Art Institute of Chicago: Monet's Water Lilies, search then read by object id."""
    search = await reader.read(
        [
            {
                "provider": "artic",
                "capability": "artworks.search",
                "options": {"query": "monet water lilies", "limit": 3},
            }
        ]
    )
    source = ok_source(recorder, search)
    hit = _find(
        recorder,
        source.records,
        "object id 16568",
        lambda item: item.identifiers.get("artic_artwork") == "16568",
    )
    recorder.expect_equal("artwork title", "Water Lilies", hit.title)
    authors = hit.facts.get("authors", [])
    recorder.expect_true(
        "artist is Claude Monet", any("Claude Monet" in str(a) for a in authors), authors
    )
    artwork_id = int(hit.identifiers["artic_artwork"])
    detail = await reader.read(
        [{"provider": "artic", "capability": "artworks.get", "options": {"artwork_id": artwork_id}}]
    )
    artwork = ok_source(recorder, detail).records[0]
    recorder.expect_equal("detail title", "Water Lilies", artwork.title)
    recorder.expect_equal("detail artist", authors, artwork.facts.get("authors"))
    recorder.expect_true(
        "year 1906",
        _text(artwork.facts, "published_at").startswith("1906"),
        artwork.facts.get("published_at"),
    )
    recorder.record_answer("artic", {"id": "16568", "title": artwork.title, "url": artwork.url})


async def task_books_butler(reader: Reader, recorder: Recorder) -> None:
    """Open Library: Octavia Butler's Parable of the Sower, search then read the work."""
    search = await reader.read(
        [
            {
                "provider": "openlibrary",
                "capability": "books.search",
                "options": {"query": "octavia butler", "limit": 3},
            }
        ]
    )
    source = ok_source(recorder, search)
    hit = _find(
        recorder,
        source.records,
        "work OL35623W",
        lambda item: item.identifiers.get("openlibrary_work") == "OL35623W",
    )
    recorder.expect_equal("work title", "Parable of the Sower", hit.title)
    detail = await reader.read(
        [{"provider": "openlibrary", "capability": "works.get", "options": {"work_id": "OL35623W"}}]
    )
    work = ok_source(recorder, detail).records[0]
    recorder.expect_equal("detail title", "Parable of the Sower", work.title)
    recorder.expect_equal(
        "work id round-trip", "OL35623W", work.identifiers.get("openlibrary_work")
    )
    recorder.expect_true(
        "publication year 1993",
        _text(work.facts, "published_at").startswith("1993"),
        work.facts.get("published_at"),
    )
    recorder.expect_true(
        "canonical work URL",
        work.url == "https://openlibrary.org/works/OL35623W",
        work.url,
    )
    recorder.record_answer(
        "openlibrary", {"work": "OL35623W", "title": work.title, "url": work.url}
    )


async def task_zip_to_weather(reader: Reader, recorder: Recorder) -> None:
    """Follow-up chain: ZIP 90210 to coordinates, then live weather at those coordinates."""
    lookup = await reader.read(
        [
            {
                "provider": "zippopotam",
                "capability": "postal.lookup",
                "options": {"country": "us", "postal_code": "90210"},
            }
        ]
    )
    place = ok_source(recorder, lookup).records[0]
    recorder.expect_true("place is Beverly Hills", "Beverly Hills" in place.title, place.title)
    recorder.expect_equal("state code", "CA", place.identifiers.get("state_code"))
    latitude = place.facts.get("latitude")
    longitude = place.facts.get("longitude")
    recorder.expect_true(
        "latitude near 34.09",
        _is_number(latitude) and abs(float(latitude) - 34.0901) < 0.25,
        latitude,
    )
    recorder.expect_true(
        "longitude near -118.41",
        _is_number(longitude) and abs(float(longitude) + 118.4065) < 0.25,
        longitude,
    )
    recorder.expect_true(
        "postal record links weather follow-up",
        any(item.provider == "openmeteo" for item in place.related),
        [item.provider for item in place.related],
    )
    weather = await reader.read(
        [
            {
                "provider": item.provider,
                "capability": item.capability,
                "options": dict(item.options),
            }
            for item in place.related
        ]
    )
    observation = ok_source(recorder, weather).records[0]
    recorder.expect_equal("follow-up provider", "openmeteo", weather.sources[0].call.provider)
    value = observation.facts.get("value", {}).get("temperature_2m")
    recorder.expect_true(
        "celsius value is a plausible temperature",
        _is_number(value) and -40.0 < float(value) < 60.0,
        value,
    )
    recorder.expect_equal("unit is celsius", "°C", observation.facts.get("unit"))
    dimensions = observation.facts.get("dimensions", {})
    recorder.expect_true(
        "weather coordinates match the place",
        abs(float(dimensions.get("latitude", 999)) - float(latitude)) < 0.5
        and abs(float(dimensions.get("longitude", 999)) - float(longitude)) < 0.5,
        dimensions,
    )
    fahrenheit = await reader.read(
        [
            {
                "provider": "openmeteo",
                "capability": "forecast.get",
                "options": {
                    **dict(weather.sources[0].call.options),
                    "temperature_unit": "fahrenheit",
                },
            }
        ]
    )
    converted = ok_source(recorder, fahrenheit).records[0]
    f_value = converted.facts.get("value", {}).get("temperature_2m")
    recorder.expect_equal("unit is fahrenheit", "°F", converted.facts.get("unit"))
    recorder.expect_true(
        "fahrenheit value consistent with celsius reading",
        _is_number(f_value) and abs(float(f_value) - (float(value) * 9 / 5 + 32)) < 1.5,
        {"celsius": value, "fahrenheit": f_value},
    )
    recorder.record_answer(
        "weather",
        {
            "place": place.title,
            "latitude": latitude,
            "longitude": longitude,
            "temperature_c": value,
            "temperature_f": f_value,
        },
    )


async def task_springfield_disambiguation(reader: Reader, recorder: Recorder) -> None:
    """Same-name disambiguation: many Springfields, distinct places, weather for one."""
    search = await reader.read(
        [
            {
                "provider": "photon",
                "capability": "places.search",
                "options": {"query": "Springfield", "limit": 5},
            }
        ]
    )
    source = ok_source(recorder, search)
    recorder.expect_true(
        "multiple distinct places", len(source.records) >= 2, len(source.records)
    )
    recorder.expect_true(
        "distinct place identifiers",
        len({item.id for item in source.records}) == len(source.records),
        [item.id for item in source.records],
    )
    addresses = [_text(item.facts, "address") for item in source.records]
    recorder.expect_true(
        "addresses distinguish the same-named cities",
        len(set(addresses)) == len(addresses),
        addresses,
    )
    for place in source.records:
        recorder.expect_true(
            f"coordinates present for {place.id}",
            _is_number(place.facts.get("latitude")) and _is_number(place.facts.get("longitude")),
            place.facts,
        )
    first = source.records[0]
    weather = await reader.read(
        [
            {
                "provider": item.provider,
                "capability": item.capability,
                "options": dict(item.options),
            }
            for item in first.related
        ]
    )
    observation = ok_source(recorder, weather).records[0]
    temperature = observation.facts.get("value", {}).get("temperature_2m")
    recorder.expect_true(
        f"weather resolved for the chosen Springfield ({addresses[0]})",
        _is_number(temperature) and -40.0 < float(temperature) < 60.0,
        temperature,
    )
    recorder.record_answer(
        "springfield",
        {
            "distinct_addresses": sorted(set(addresses)),
            "chosen": {"id": first.id, "address": addresses[0]},
            "temperature_c": temperature,
        },
    )


async def task_federal_register_roundtrip(reader: Reader, recorder: Recorder) -> None:
    """Federal Register: search a rule, then read it by document number."""
    search = await reader.read(
        [
            {
                "provider": "federalregister",
                "capability": "documents.search",
                "options": {"query": "national monument", "limit": 2},
            }
        ]
    )
    source = ok_source(recorder, search)
    hit = source.records[0]
    document_number = hit.identifiers.get("federal_register_document", "")
    recorder.expect_true(
        "document number is the FR citation format",
        len(document_number) >= 9 and "-" in document_number,
        document_number,
    )
    detail = await reader.read(
        [
            {
                "provider": "federalregister",
                "capability": "documents.get",
                "options": {"document_number": document_number},
            }
        ]
    )
    document = ok_source(recorder, detail).records[0]
    recorder.expect_equal("detail title matches search hit", hit.title, document.title)
    recorder.expect_equal(
        "document number round-trip",
        document_number,
        document.identifiers.get("federal_register_document"),
    )
    recorder.expect_true(
        "canonical federalregister.gov URL",
        bool(document.url) and document.url.startswith("https://www.federalregister.gov/documents/"),
        document.url,
    )
    recorder.expect_true(
        "document type present",
        bool(_text(document.facts, "document_type")),
        document.facts,
    )
    recorder.record_answer(
        "federal_register",
        {"document_number": document_number, "title": document.title, "url": document.url},
    )


async def task_usaspending_awards(reader: Reader, recorder: Recorder) -> None:
    """USAspending: federal award search returns real money fields."""
    evidence = await reader.read(
        [
            {
                "provider": "usaspending",
                "capability": "awards.search",
                "options": {"query": "broadband", "limit": 2},
            }
        ]
    )
    source = ok_source(recorder, evidence)
    for award in source.records:
        recorder.expect_true(
            f"award {award.id} recipient named",
            bool(award.facts.get("recipient_name")),
            award.facts.get("recipient_name"),
        )
        amount = award.facts.get("amount")
        recorder.expect_true(
            f"award {award.id} positive amount",
            _is_number(amount) and float(amount) > 0,
            amount,
        )
        recorder.expect_equal(f"award {award.id} currency", "USD", award.facts.get("currency"))
        recorder.expect_true(
            f"award {award.id} awarding agency",
            bool(award.facts.get("awarding_agency")),
            award.facts.get("awarding_agency"),
        )
        recorder.expect_true(
            f"award {award.id} usaspending.gov URL",
            bool(award.url) and award.url.startswith("https://www.usaspending.gov/award/"),
            award.url,
        )
    recorder.record_answer(
        "usaspending",
        {
            "awards": [
                {
                    "id": award.identifiers.get("award_id"),
                    "recipient": award.facts.get("recipient_name"),
                    "amount": award.facts.get("amount"),
                    "agency": award.facts.get("awarding_agency"),
                    "url": award.url,
                }
                for award in source.records
            ]
        },
    )


async def task_hiring_greenhouse(reader: Reader, recorder: Recorder) -> None:
    """Greenhouse public job board: Stripe postings are real jobs at the company."""
    evidence = await reader.read(
        [
            {
                "provider": "greenhouse",
                "capability": "jobs.list",
                "options": {"board_token": "stripe"},
            }
        ]
    )
    source = ok_source(recorder, evidence)
    recorder.expect_true("jobs returned", len(source.records) >= 1, len(source.records))
    for job in source.records:
        recorder.expect_equal(f"job {job.id} organization", "Stripe", job.facts.get("organization"))
        recorder.expect_true(f"job {job.id} has title", bool(job.title), job.title)
        recorder.expect_true(
            f"job {job.id} has URL",
            bool(job.url) and job.url.startswith("https://stripe.com/"),
            job.url,
        )
        recorder.expect_true(
            f"job {job.id} has location",
            bool(job.facts.get("locations")),
            job.facts.get("locations"),
        )
    recorder.expect_true(
        "job ids unique",
        len({job.id for job in source.records}) == len(source.records),
        source.records,
    )
    recorder.record_answer(
        "greenhouse",
        {
            "organization": "Stripe",
            "titles": [job.title for job in source.records],
            "urls": [job.url for job in source.records],
        },
    )


async def task_fdic_first_citizens(reader: Reader, recorder: Recorder) -> None:
    """FDIC BankFind: First-Citizens Bank & Trust, search then read by CERT."""
    search = await reader.read(
        [
            {
                "provider": "fdic-banks",
                "capability": "institutions.search",
                "options": {"name": "First Citizens", "state": "NC", "limit": 3},
            }
        ]
    )
    source = ok_source(recorder, search)
    hit = _find(
        recorder,
        source.records,
        "FDIC CERT 11063",
        lambda item: item.identifiers.get("fdic_cert") == "11063",
    )
    expected_name = "First-Citizens Bank & Trust Company"
    recorder.expect_true("institution name", hit.title.startswith(expected_name), hit.title)
    detail = await reader.read(
        [{"provider": "fdic-banks", "capability": "institutions.get", "options": {"cert": 11063}}]
    )
    bank = ok_source(recorder, detail).records[0]
    recorder.expect_equal("CERT round-trip", "11063", bank.identifiers.get("fdic_cert"))
    recorder.expect_true(
        "detail name matches", bank.title.startswith(expected_name), bank.title
    )
    recorder.expect_equal(
        "official website", "https://www.firstcitizens.com", _text(bank.facts, "website")
    )
    recorder.expect_equal(
        "headquartered in North Carolina",
        "North Carolina",
        _text(bank.facts, "jurisdiction"),
    )
    recorder.record_answer("fdic", {"cert": "11063", "name": bank.title, "url": bank.url})


async def task_fx_rates(reader: Reader, recorder: Recorder) -> None:
    """ECB reference rates via Frankfurter: EUR/USD in early January 2024."""
    evidence = await reader.read(
        [
            {
                "provider": "frankfurter",
                "capability": "rates.range",
                "options": {
                    "start_date": "2024-01-02",
                    "end_date": "2024-01-05",
                    "base": "EUR",
                    "symbols": ["USD"],
                },
            }
        ],
        limit=5,
    )
    source = ok_source(recorder, evidence)
    recorder.expect_true(
        "at least 3 reference days", len(source.records) >= 3, len(source.records)
    )
    for rate in source.records:
        recorder.expect_equal(
            f"rate {rate.id} metric", "fx_rate:EUR/USD", _text(rate.facts, "metric")
        )
        value = rate.facts.get("value")
        recorder.expect_true(
            f"rate {rate.id} plausible for January 2024 (about 1.09)",
            _is_number(value) and 1.05 < float(value) < 1.15,
            value,
        )
        recorder.expect_equal(f"rate {rate.id} unit", "USD per 1 EUR", rate.facts.get("unit"))
        observed = _text(rate.facts, "observed_at")
        recorder.expect_true(
            f"rate {rate.id} observed within the requested range",
            "2024-01-02" <= observed[:10] <= "2024-01-05",
            observed,
        )
    rates_by_id = {item.id: item.facts.get("value") for item in source.records}
    recorder.record_answer("fx_rates", rates_by_id)


async def task_us_debt(reader: Reader, recorder: Recorder) -> None:
    """Treasury Debt to the Penny: known historical values for 2024-11-29 and 12-02."""
    evidence = await reader.read(
        [
            {
                "provider": "treasury-fiscaldata",
                "capability": "debt_to_penny.series",
                "options": {"start_date": "2024-11-29", "end_date": "2024-12-02"},
            }
        ]
    )
    source = ok_source(recorder, evidence)
    by_date: dict[str, Record] = {}
    for record in source.records:
        recorder.expect_equal(
            f"debt {record.id} metric",
            "total_public_debt_outstanding_usd",
            _text(record.facts, "metric"),
        )
        recorder.expect_equal(f"debt {record.id} unit", "USD", record.facts.get("unit"))
        value = record.facts.get("value")
        recorder.expect_true(
            "debt magnitude above $33T and below $39T (public figure ~$36T in Nov 2024)",
            _is_number(value) and 33_000_000_000_000 < float(value) < 39_000_000_000_000,
            value,
        )
        observed = _text(record.facts, "observed_at")[:10]
        recorder.expect_true(
            f"debt {record.id} date within range",
            "2024-11-29" <= observed <= "2024-12-02",
            observed,
        )
        by_date[observed] = record
    recorder.expect_true("series includes 2024-11-29", "2024-11-29" in by_date, sorted(by_date))
    recorder.expect_true("series includes 2024-12-02", "2024-12-02" in by_date, sorted(by_date))
    if "2024-11-29" in by_date and "2024-12-02" in by_date:
        recorder.expect_true(
            "debt grew between the two dates",
            float(by_date["2024-12-02"].facts["value"])
            > float(by_date["2024-11-29"].facts["value"]),
            {day: item.facts.get("value") for day, item in by_date.items()},
        )
    recorder.record_answer(
        "us_debt", {day: item.facts.get("value") for day, item in sorted(by_date.items())}
    )


async def task_uk_parliament_member(reader: Reader, recorder: Recorder) -> None:
    """UK Parliament register: Boris Johnson is member 1423 for Uxbridge and South Ruislip."""
    evidence = await reader.read(
        [
            {
                "provider": "uk-parliament",
                "capability": "members.search",
                "options": {"name": "Boris Johnson", "limit": 3},
            }
        ]
    )
    source = ok_source(recorder, evidence)
    hit = _find(
        recorder, source.records, "member id 1423", lambda item: item.id.endswith("member/1423")
    )
    recorder.expect_equal("member name", "Boris Johnson", hit.title)
    roles = hit.facts.get("roles", [])
    recorder.expect_true("served in the House of Commons", "House of Commons" in roles, roles)
    recorder.expect_true(
        "constituency Uxbridge and South Ruislip", "Uxbridge and South Ruislip" in roles, roles
    )
    recorder.expect_true(
        "parliament member URL", bool(hit.url) and "members.parliament.uk" in hit.url, hit.url
    )
    recorder.record_answer(
        "uk_parliament",
        {"id": hit.id, "title": hit.title, "roles": roles, "url": hit.url},
    )


async def task_honest_absence(reader: Reader, recorder: Recorder) -> None:
    """Failures stay honest: clean not_found errors and partial mixed evidence."""
    absent = await reader.read(
        [
            {
                "provider": "fdic-banks",
                "capability": "institutions.get",
                "options": {"cert": 999999},
            }
        ]
    )
    recorder.expect_equal("absence evidence status", "failed", absent.status)
    recorder.expect_equal("absence record count", 0, absent.record_count)
    expect_not_found(recorder, absent.sources[0])
    absent_charity = await reader.read(
        [
            {
                "provider": "uk-findthatcharity",
                "capability": "organizations.get",
                "options": {"orgid": "GB-CHC-9999999"},
            }
        ]
    )
    expect_not_found(recorder, absent_charity.sources[0])
    mixed = await reader.read(
        [
            {
                "provider": "eu-vies",
                "capability": "companies.vat_check",
                "options": {"country_code": "IE", "vat_number": "6388047V"},
            },
            {
                "provider": "fdic-banks",
                "capability": "institutions.get",
                "options": {"cert": 999999},
            },
        ]
    )
    recorder.expect_equal("mixed evidence status", "partial", mixed.status)
    recorder.expect_equal("mixed ok source", "ok", mixed.sources[0].status)
    recorder.expect_true(
        "ok source answered the real question",
        mixed.sources[0].records
        and mixed.sources[0].records[0].title == "GOOGLE IRELAND LIMITED",
        [item.title for item in mixed.sources[0].records],
    )
    recorder.expect_equal("mixed failing source", "error", mixed.sources[1].status)
    mixed_error = mixed.sources[1].error.code if mixed.sources[1].error else None
    recorder.expect_equal("mixed failure code", "not_found", mixed_error)
    recorder.record_answer(
        "absence",
        {
            "fdic_999999": "not_found",
            "charity_9999999": "not_found",
            "mixed_status": mixed.status,
        },
    )


async def task_sec_apple(reader: Reader, recorder: Recorder) -> None:
    """SEC EDGAR: Apple's CIK and 10-K filings (requires PERGAMON_CONTACT_EMAIL)."""
    company = await reader.read(
        [{"provider": "sec", "capability": "companies.get", "options": {"identifier": "AAPL"}}]
    )
    org = ok_source(recorder, company).records[0]
    recorder.expect_equal("company name", "Apple Inc.", org.title)
    recorder.expect_true(
        "CIK is Apple's public 320193",
        org.identifiers.get("cik", "").lstrip("0") == "320193",
        org.identifiers.get("cik"),
    )
    recorder.expect_true(
        "tickers include AAPL", "AAPL" in org.facts.get("tickers", []), org.facts.get("tickers")
    )
    filings = await reader.read(
        [
            {
                "provider": "sec",
                "capability": "filings.search",
                "options": {"identifier": "AAPL", "form": "10-K", "limit": 2},
            }
        ]
    )
    source = ok_source(recorder, filings)
    for filing in source.records:
        recorder.expect_true(
            f"filing {filing.id} is a 10-K", filing.title.endswith("10-K"), filing.title
        )
        recorder.expect_true(
            f"filing {filing.id} has SEC URL",
            bool(filing.url) and "sec.gov" in filing.url,
            filing.url,
        )
    recorder.record_answer(
        "sec",
        {"cik": org.identifiers.get("cik"), "filings": [item.id for item in source.records]},
    )


@dataclass
class TaskSpec:
    id: str
    question: str
    run: Callable[[Reader, Recorder], Awaitable[None]]
    requires_contact_email: bool = False


TASKS: list[TaskSpec] = [
    TaskSpec(
        id="papers-doi-dedup",
        question=(
            "Two indexes report the Nature paper https://doi.org/10.1038/nature12373 - do they "
            "deduplicate to one canonical DOI, and is the title really the nanothermometry paper?"
        ),
        run=task_papers_doi_dedup,
    ),
    TaskSpec(
        id="nonprofit-us-sierra-club",
        question=(
            "Find the Sierra Club in the IRS register of U.S. nonprofits and confirm its EIN; "
            "also confirm which organization EIN 53-0242652 belongs to."
        ),
        run=task_nonprofit_us_sierra_club,
    ),
    TaskSpec(
        id="charity-uk-rspb",
        question="Is UK charity number 207076 the RSPB, active, and does it publish its website?",
        run=task_charity_uk_rspb,
    ),
    TaskSpec(
        id="company-lei-disambiguation",
        question=(
            "Resolve 'Siemens Advanta Solutions GmbH' in the global LEI registry: distinct "
            "entities get distinct LEIs, and the LEI resolves back to the same legal name."
        ),
        run=task_company_lei_disambiguation,
    ),
    TaskSpec(
        id="company-vat-vies",
        question="Is VAT IE 6388047V registered and valid, and to which trader does it belong?",
        run=task_company_vat_vies,
    ),
    TaskSpec(
        id="company-cnpj-brasil",
        question="Which Brazilian company holds CNPJ 00000000000191 and is it active?",
        run=task_company_cnpj_brasil,
    ),
    TaskSpec(
        id="museum-monet",
        question=(
            "Find Monet's Water Lilies at the Art Institute of Chicago and read the object record."
        ),
        run=task_museum_monet,
    ),
    TaskSpec(
        id="books-butler",
        question=(
            "In Open Library, find Octavia Butler's Parable of the Sower and read the work record."
        ),
        run=task_books_butler,
    ),
    TaskSpec(
        id="zip-to-weather",
        question="What place is ZIP 90210, and what is the weather there right now, in C and F?",
        run=task_zip_to_weather,
    ),
    TaskSpec(
        id="springfield-disambiguation",
        question=(
            "Geocode 'Springfield', show the distinct same-named cities, and get weather for one."
        ),
        run=task_springfield_disambiguation,
    ),
    TaskSpec(
        id="federal-register-roundtrip",
        question=(
            "Find a Federal Register document on national monuments and read it by document number."
        ),
        run=task_federal_register_roundtrip,
    ),
    TaskSpec(
        id="usaspending-awards",
        question="Which recipients hold federal awards mentioning broadband, and for how much?",
        run=task_usaspending_awards,
    ),
    TaskSpec(
        id="hiring-greenhouse-stripe",
        question="List open roles on Stripe's public Greenhouse job board.",
        run=task_hiring_greenhouse,
    ),
    TaskSpec(
        id="fdic-first-citizens",
        question=(
            "Which FDIC-insured bank in North Carolina is CERT 11063, and what is its website?"
        ),
        run=task_fdic_first_citizens,
    ),
    TaskSpec(
        id="fx-rates",
        question="What were the EUR/USD ECB reference rates during 2-5 January 2024?",
        run=task_fx_rates,
    ),
    TaskSpec(
        id="us-debt",
        question=(
            "How much was total U.S. public debt outstanding on 29 November and 2 December 2024?"
        ),
        run=task_us_debt,
    ),
    TaskSpec(
        id="uk-parliament-member",
        question="Who is UK Parliament member 1423 and which constituency did they sit for?",
        run=task_uk_parliament_member,
    ),
    TaskSpec(
        id="honest-absence",
        question=(
            "Do nonexistent FDIC CERT 999999 and charity GB-CHC-9999999 come back as clean "
            "not_found errors, and does mixed evidence report 'partial' instead of success?"
        ),
        run=task_honest_absence,
    ),
    TaskSpec(
        id="sec-apple",
        question="What is Apple's SEC CIK, and do its recent 10-K filings resolve to documents?",
        run=task_sec_apple,
        requires_contact_email=True,
    ),
]


# --- live client -----------------------------------------------------------------


@dataclass
class ToolTiming:
    tool: str
    seconds: float


class McpRunner:
    """Runs tasks against the real compact stdio server via the shipped MCP client."""

    def __init__(self, session: ClientSession) -> None:
        self._session = session
        self.tool_calls = 0
        self.timings: list[ToolTiming] = []
        self.sources: list[dict[str, JsonValue]] = []
        self._recorder = Recorder()

    @property
    def recorder(self) -> Recorder:
        return self._recorder

    async def _call(self, tool: str, arguments: dict[str, JsonValue]) -> Evidence:
        start = time.monotonic()
        result = await self._session.call_tool(tool, arguments)
        elapsed = time.monotonic() - start
        self.tool_calls += 1
        self.timings.append(ToolTiming(tool, elapsed))
        if result.isError or result.structuredContent is None:
            text = "; ".join(getattr(c, "text", "") for c in result.content)
            raise CheckFailure(f"{tool} failed: {text[:400]}")
        body = result.structuredContent
        if not body.get("success", True):
            error = body.get("error") or {}
            raise CheckFailure(
                f"{tool} returned an error envelope: {error.get('code')}: {error.get('message')}"
            )
        try:
            evidence = Evidence.model_validate(body)
            for source in evidence.sources:
                proof = source.provenance
                self.sources.append({
                    "provider": source.call.provider,
                    "capability": source.call.capability,
                    "status": source.status,
                    "error_code": source.error.code if source.error else None,
                    "http": proof.upstream_status if proof else None,
                    "fetched_at": proof.fetched_at.isoformat() if proof else None,
                    "urls": list[JsonValue](proof.source_urls) if proof else [],
                })
            return evidence
        except ValidationError as exc:
            raise CheckFailure(f"{tool} returned invalid evidence: {exc}") from exc

    async def read(self, calls: list[dict[str, JsonValue]], limit: int = 3) -> Evidence:
        return await self._call("read_records", {"calls": calls, "limit": limit})

    async def research(self, topic: str, query: str, providers: list[str]) -> Evidence:
        return await self._call(
            "research",
            {"topic": topic, "query": query, "providers": providers, "fresh": True},
        )


def server_environment() -> dict[str, str]:
    keys = (
        "PATH", "HOME", "UV_CACHE_DIR", "PERGAMON_CONTACT_EMAIL", "PERGAMON_REQUEST_TIMEOUT_SECONDS"
    )
    return {
        key: value
        for key, value in os.environ.items()
        if key in keys
    }


def _scrub(text: str) -> str:
    """Keep local filesystem paths out of any committed summary."""
    return text.replace(os.path.expanduser("~"), "~").replace(str(REPO), ".")


def _task_result(
    spec: TaskSpec, runner: McpRunner, status: str, error: str | None, elapsed: float
) -> dict[str, JsonValue]:
    return {
        "id": spec.id,
        "question": spec.question,
        "status": status,
        "tool_calls": runner.tool_calls,
        "elapsed_seconds": round(elapsed, 2),
        "tool_timings": [
            {"tool": timing.tool, "seconds": round(timing.seconds, 2)}
            for timing in runner.timings
        ],
        "sources": runner.sources,
        "answers": runner.recorder.answers,
        "checks": [
            {
                "description": check.description,
                "expected": _clip(check.expected),
                "actual": _clip(check.actual),
                "ok": check.ok,
            }
            for check in runner.recorder.checks
        ],
        "error": error,
    }


def _clip(value: object, limit: int = 240) -> object:
    if isinstance(value, str) and len(value) > limit:
        return value[:limit] + "..."
    if isinstance(value, (set, frozenset)):
        return sorted(str(item) for item in value)
    if isinstance(value, tuple):
        return list(value)
    if isinstance(value, str) or not isinstance(value, dict):
        return value
    return {key: _clip(item, limit) for key, item in value.items()}


def skipped_result(spec: TaskSpec) -> dict[str, JsonValue]:
    return {
        "id": spec.id,
        "question": spec.question,
        "status": "skipped",
        "reason": "PERGAMON_CONTACT_EMAIL is not set; SEC EDGAR needs a contact address",
        "tool_calls": 0,
        "elapsed_seconds": 0.0,
        "tool_timings": [],
        "answers": {},
        "checks": [],
        "error": None,
    }


async def run_suite(
    output: Path,
    task_timeout: float,
    only: list[str] | None = None,
) -> dict[str, JsonValue]:
    from mcp import StdioServerParameters
    from mcp.client.stdio import stdio_client

    specs = [task for task in TASKS if not only or task.id in only]
    missing = set(only or []) - {task.id for task in specs}
    if missing:
        raise SystemExit(f"Unknown tasks: {sorted(missing)}")

    params = StdioServerParameters(
        command=sys.executable, args=SERVER_ARGS, cwd=REPO, env=server_environment()
    )
    started = time.monotonic()
    results: list[dict[str, JsonValue]] = []
    async with stdio_client(params) as (read_stream, write_stream), ClientSession(
        read_stream, write_stream
    ) as session:
        initialize = await session.initialize()
        for spec in specs:
            if spec.requires_contact_email and not os.environ.get("PERGAMON_CONTACT_EMAIL"):
                results.append(skipped_result(spec))
                continue
            runner = McpRunner(session)
            start = time.monotonic()
            status = "passed"
            error: str | None = None
            try:
                async with asyncio.timeout(task_timeout):
                    await spec.run(runner, runner.recorder)
            except CheckFailure as exc:
                status = "failed"
                error = _scrub(str(exc))[:600]
            except TimeoutError:
                status = "failed"
                error = f"task timed out after {task_timeout}s"
            except Exception as exc:  # noqa: BLE001 - surface the real error in the summary
                status = "failed"
                error = _scrub(f"{type(exc).__name__}: {exc}")[:600]
            elapsed = time.monotonic() - start
            results.append(_task_result(spec, runner, status, error, elapsed))
    elapsed = time.monotonic() - started
    return {
        "suite": "verify_answers",
        "generated_at": datetime.now(UTC).isoformat(),
        "server": {
            # Portable description: no local paths, safe to commit or share.
            "command": ["uv", "run", "python", *SERVER_ARGS],
            "compact": True,
            "server_name": initialize.serverInfo.name,
            "server_version": initialize.serverInfo.version,
        },
        "totals": {
            "tasks": len(results),
            "passed": sum(1 for t in results if t["status"] == "passed"),
            "failed": sum(1 for t in results if t["status"] == "failed"),
            "skipped": sum(1 for t in results if t["status"] == "skipped"),
            "tool_calls": sum(t["tool_calls"] for t in results),
            "elapsed_seconds": round(elapsed, 2),
        },
        "tasks": results,
    }


def write_summary(summary: dict[str, JsonValue], output: Path) -> None:
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(summary, indent=1) + "\n")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--output", type=Path, default=Path("docs/field-accuracy.json"), help="Summary JSON path"
    )
    parser.add_argument("--timeout", type=float, default=120.0, help="Per-task timeout seconds")
    parser.add_argument("--tasks", nargs="*", help="Run only these task ids")
    args = parser.parse_args()
    summary = asyncio.run(run_suite(args.output, args.timeout, args.tasks))
    write_summary(summary, args.output)
    totals = summary["totals"]
    print(
        f"{totals['passed']} passed, {totals['failed']} failed, {totals['skipped']} skipped, "
        f"{totals['tool_calls']} tool calls in {totals['elapsed_seconds']}s -> {args.output}"
    )
    for task in summary["tasks"]:
        if task["status"] != "passed":
            print(f"  {task['status']}: {task['id']}: {task.get('error') or task.get('reason')}")
    raise SystemExit(1 if totals["failed"] else 0)


if __name__ == "__main__":
    main()
