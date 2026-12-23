"""Ask EPA, CMS and FAA real questions and print what came back.

Skips the FAA without its local import and SAM.gov without PERGAMON_SAM_API_KEY.
Exits with 1 if a source fails or returns nothing.
"""

from __future__ import annotations

import asyncio
import json
import time
from datetime import UTC, datetime

from pergamon.config import Settings
from pergamon.errors import PergamonError, ProviderNotConfigured
from pergamon.http import HttpGateway
from pergamon.providers.federal_registers import build_adapters

THIS_YEAR = f"{datetime.now(UTC).year}-01-01"
QUESTIONS: list[tuple[str, str, dict[str, object], str, tuple[str, ...]]] = [
    ("epa-facilities", "plants.search", {"parent": "Tyson", "state": "AR", "limit": 3},
     "plants", ("name", "tri_facility_id", "parent_company")),
    ("epa-facilities", "plants.search", {"chemical": "nickel", "state": "MI", "limit": 3},
     "plants", ("name", "chemicals")),
    ("epa-facilities", "plants.chemicals", {"tri_facility_id": "72801TYSNFPOBOX"},
     "chemicals", ("chemical", "released_on_site", "by_route", "short_form")),
    ("epa-facilities", "facilities.search", {"name": "Tyson", "state": "AR", "limit": 3},
     "facilities", ("name", "address")),
    ("cms-care-compare", "hospitals.ratings", {"state": "OH", "min_rating": 5, "limit": 3},
     "hospitals", ("name", "overall_rating")),
    ("cms-care-compare", "nursing-homes.search",
     {"state": "TX", "min_beds": 150, "changed_owner": True, "limit": 3},
     "nursing_homes", ("name", "beds", "chain", "fines_usd")),
    ("cms-open-payments", "payments.by_clinician", {"npi": "1003020595"},
     "clinicians", ("name", "total_usd", "years")),
    ("cms-open-payments", "payments.by_clinician",
     {"first_name": "Barry", "last_name": "Simmons", "year": 2025},
     "clinicians", ("name", "npi", "total_usd")),
    ("faa-aircraft", "owners.search", {"aircraft_class": "jet", "state": "OH", "limit": 3},
     "owners", ("owner", "aircraft", "jets")),
    ("faa-aircraft", "aircraft.search",
     {"aircraft_class": "jet", "registered_since": THIS_YEAR, "limit": 3},
     "aircraft", ("owner", "make", "model", "tail_number", "registered")),
    ("sam-gov", "opportunities.search", {"title": "roof", "limit": 3},
     "bids", ("title", "deadline")),
    ("sam-gov", "contractors.search", {"name": "Leidos"},
     "contractors", ("name", "business_types")),
]


async def main() -> int:
    settings = Settings()
    http = HttpGateway(settings)
    adapters = {a.provider_id: a for a in build_adapters(settings, http)}
    failed = 0
    print("### Federal registers\n\n| Source | Question | Seconds | Total | First results |")
    print("| --- | --- | ---: | ---: | --- |")
    try:
        for provider, capability, options, label, columns in QUESTIONS:
            adapter = adapters[provider]
            try:
                adapter.check_configuration()
            except ProviderNotConfigured:
                continue
            model = adapter.capability(capability).input_model.model_validate(options)
            start = time.monotonic()
            total: object = ""
            try:
                result = await adapter.execute(capability, model, request_id="check")
                rows = result.data[label]
                total = result.data.get("total") or result.data.get("count")
                shown = json.dumps([{c: r.get(c) for c in columns} for r in rows[:3]])
                failed += not rows
            except PergamonError as exc:
                failed += 1
                shown = f"FAILED: {exc.message}"
            took = time.monotonic() - start
            asked = json.dumps(options)
            print(f"| {provider}:{capability} | {asked} | {took:.1f} | {total} | {shown[:900]} |")
    finally:
        await http.close()
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
