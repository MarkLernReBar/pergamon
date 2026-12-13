"""Select cited records on the existing gateway and retain partial evidence."""

from __future__ import annotations

import re
import unicodedata

from pergamon import (
    banks,
    datasets,
    exact,
    forecast,
    language,
    operators,
    packages,
    papers,
    places,
    registration,
)
from pergamon.contractors import contractors, followup_providers
from pergamon.intent import decide
from pergamon.intents import (
    Route,
    entertainment,
    filings,
    holdings,
    organizations,
    snapshots,
    software_media,
)
from pergamon.intents.civic import CatalogRoute
from pergamon.intents.contractors import LicenseCohort
from pergamon.intents.environment import EnvironmentRoute
from pergamon.intents.exact_codes import CodeQuery
from pergamon.intents.legislation import ChamberFilter
from pergamon.intents.repositories import RepositoryQuery
from pergamon.intents.words import WordQuery
from pergamon.planning import PlanRequest
from pergamon.questions import AskRequest, Coverage, Report, Row
from pergamon.research import RecordCall, Research
from pergamon.run import Pick, Run
from pergamon.tables import check_previous, finish


def normalized(text: str) -> str:
    return " ".join(re.findall(r"\w+", unicodedata.normalize("NFKC", text).casefold()))


def _name(pick: Pick) -> set[str]:
    return {
        normalized(item)
        for item in [
            pick.record.title,
            pick.record.facts.get("name"),
            pick.record.facts.get("legal_name"),
        ]
        if isinstance(item, str)
    }


def _select(run: Run, route: Route, records: list[Pick]) -> list[Pick]:
    if not records:
        return []
    distinct: dict[str, Pick] = {}
    for item in records:
        if item.record.id in distinct and item.record != distinct[item.record.id].record:
            run.note(
                "A record ID had different source values. Inspect both versions.", incomplete=True
            )
        distinct.setdefault(item.record.id, item)
    selected = list(distinct.values())
    if route.kind == "weather" and route.calls[0].capability == "geocoding.search":
        return forecast.select_city(run, route, selected)
    if route.subject:
        target = normalized(route.subject)
        exact = [p for p in selected if target in _name(p)]
        if exact:
            if route.unique:
                selected = exact
            else:
                selected = exact + [p for p in selected if p not in exact]
    if route.unique and len(selected) > 1:
        run.note("Several candidates remain. Supply a jurisdiction or record ID.", incomplete=True)
    return selected


def _follow(pick: Pick, kind: str) -> RecordCall | None:
    record = pick.record
    link = (
        record.detail
        if kind in ("detail", "dataset")
        else (record.related[0] if record.related else None)
    )
    return RecordCall.model_validate(link.model_dump()) if link else None


async def _lookup(run: Run, route: Route) -> list[Row]:
    report = run.report
    size = min(route.limit or run.request.limit or 10, run.request.limit or 200)
    daily = route.kind == "weather" and forecast.period(run.request.question)
    if daily and report.calls[0].provider != "nws":
        size = 16
    if isinstance(route, ChamberFilter):
        page = await run.read(
            report.calls[0],
            int(str(report.calls[0].options["limit"])),
            columns=(route.record_field,),
        )
        run.note("Filtered the retrieved page only. Member records may include past terms.")
        return [
            p.row()
            for p in page
            if route.chamber.casefold()
            in str(p.record.facts.get(route.record_field, "")).casefold()
        ][:size]
    if len(report.calls) == 1:
        groups = [await run.read(report.calls[0], size)]
    else:
        groups = await run.read_many(report.calls, size)
    if not any(groups) and route.alternatives:
        for substitute in route.alternatives:
            alternate = await run.read(substitute, size)
            if alternate:
                run.note(
                    "The primary lookup had no usable records. "
                    f"Results came from {substitute.provider}."
                )
                groups = [alternate]
                break
    if any(groups) and not all(groups):
        run.note("Some requested sources returned no records.", incomplete=True)
    records = _select(run, route, [p for group in groups for p in group])
    if not records:
        return []
    if isinstance(route, CodeQuery) and route.identifier_kind == "app_rating":
        row = records[0].row()
        if "average_rating" not in row.fields:
            row.gaps["average_rating"] = "No rating was reported for this storefront."
        return [row]
    if isinstance(route, RepositoryQuery):
        run.note(
            "The publisher ranks these search hits. Some terms may occur only in the full text. "
            "Check the cited record before treating a result as evidence for a claim."
        )
    if (looked_up := exact.readback(run, records)) is not None:
        return looked_up
    if any(s.next_call for s in report.sources):
        run.note("Results cover a bounded page. Use the last next_call to continue.")
    ambiguous = route.unique or (
        route.kind == "weather" and report.calls[0].capability == "geocoding.search"
    )
    locator = report.sources[records[0].source]
    shared_code = (
        route.kind == "weather"
        and locator.call.capability == "postal.lookup"
        and (locator.page_records or 0) > 1
    )
    if shared_code:
        run.note(
            "Several localities share this postal code. Supply a city or coordinates for weather.",
            incomplete=True,
        )
    if shared_code or (ambiguous and len(records) > 1):
        candidates = [item.row() for item in records]
        for row in candidates:
            for f in row.fields.values():
                f.confidence = "candidate"
        return candidates
    if route.kind in ("detail", "dataset", "related", "weather"):
        first = records[0]
        if route.kind in ("detail", "dataset") and report.calls[0].capability.endswith(".get"):
            return [p.row() for p in records]
        if route.kind == "weather" and (
            first.record.kind == "observation" or report.calls[0].provider == "nws"
        ):
            if daily and first.record.kind == "observation":
                records = forecast.select_days(run, records)
            return [r.row() for r in records]
        link: RecordCall | None
        if isinstance(route, EnvironmentRoute) and route.station_search:
            search = route.station_search
            place = first.record.facts
            lat, lon = place.get("latitude"), place.get("longitude")
            if not isinstance(lat, (int, float)) or not isinstance(lon, (int, float)):
                run.note("The geocoder did not return coordinates for this place.", incomplete=True)
                return [first.row()]
            link = RecordCall(
                provider=search.provider,
                capability=search.capability,
                options={
                    "latitude": lat,
                    "longitude": lon,
                    "station_type": search.station_type,
                    "radius_km": search.radius_km,
                    "limit": search.limit,
                },
            )
            run.note("Nearby gauges use the first geocoded place. Check the place before use.")
        else:
            link = _follow(first, route.kind)
        if link is None:
            run.note("The selected result did not provide a usable follow-up.", incomplete=True)
            return [first.row()]
        if route.kind == "weather":
            link = forecast.configure(link, run.request.question)
            run.note("Weather is reported for the provider grid near the selected place.")
        children = await run.read(link, size)
        if daily:
            children = forecast.select_days(run, children)
        if not children:
            run.note("The follow-up returned no usable record.", incomplete=True)
            return [first.row()]
        if route.kind == "detail":
            return [p.row() for p in children]
        return [first.row(), *[p.row() for p in children if p.record.id != first.record.id]]
    return [p.row() for p in records]


def _providers(route: Route, question: str) -> list[str]:
    """Disclose destinations even when a dependent call needs a live record's fields."""
    providers = {c.provider for c in route.calls + route.alternatives}
    primary = route.calls[0].provider
    if isinstance(route, LicenseCohort):
        providers.update(followup_providers(route, question))
    elif isinstance(route, CatalogRoute) and datasets.label_language(route):
        providers.add("wikidata")
    elif isinstance(route, EnvironmentRoute) and route.station_search:
        providers.add(route.station_search.provider)
    elif route.kind == "weather" and primary != "nws":
        providers.add("openmeteo")
    elif isinstance(route, registration.DomesticRegister) and route.country == "BR":
        providers.add("brasilapi")
    elif isinstance(route, operators.OperatorRoute):
        providers.add("propublica-nonprofits")
    elif isinstance(route, banks.BankQuery) and route.wants_charter:
        providers.add("us-bank-charters")
    elif isinstance(route, packages.PackageClue):
        providers.add(route.registry)
    elif isinstance(route, papers.PaperRoute):
        if route.identify == "contribution":
            providers.add("arxiv")
        elif primary == "pubmed" and not route.doi and route.year:
            providers.add("europepmc")
    elif isinstance(route, holdings.HoldingsRoute) and not route.title and not route.exact:
        providers.add("wikipedia")
    elif isinstance(route, entertainment.EntertainmentRoute):
        if route.medium == "television" and primary == "wikipedia":
            providers.add("tvmaze")
        elif route.medium == "music" and primary in {"wikipedia", "itunes"}:
            providers.add("musicbrainz")
    return sorted(providers)


async def ask(service: Research, request: AskRequest, request_id: str) -> Report:
    check_previous(request)
    plan, route = decide(service.registry, PlanRequest(task=request.question, candidates=3))
    # Each hydrated story costs an extra publisher read. Match the preview to the window.
    for item in plan.calls:
        if item.provider == "hackernews" and item.capability == "feed.list" and request.limit:
            item.options["limit"] = min(request.limit, int(str(item.options.get("limit", 20))))
    recipe = request.model_copy(update={"previous": None, "preview": False, "fresh": False})
    coverage = Coverage(
        scope=route.scope if route else "No automatic research",
        possible_providers=_providers(route, request.question) if route and plan.calls else [],
    )
    report = Report(
        status="preview",
        recipe=recipe,
        question=request.question,
        guidance=plan.guidance,
        coverage=coverage,
        calls=plan.calls,
        alternatives=route.alternatives if route else [],
    )
    if not plan.calls or route is None:
        report.status = "unsupported" if plan.route == "unmatched" else "clarify"
        return report
    if request.preview:
        return report
    run = Run(service, request, report, request_id)
    if isinstance(route, WordQuery):
        rows = await language.collect(run, route)
    elif isinstance(route, filings.LatestFiling):
        rows = await filings.collect(run, route)
    elif isinstance(route, snapshots.MarketSnapshot):
        rows = await snapshots.collect(run, route)
    elif isinstance(route, CatalogRoute) and route.country:
        rows = await datasets.collect(run, route)
    elif isinstance(route, LicenseCohort):
        rows = await contractors(run, route)
    elif isinstance(route, (registration.DomesticRegister, registration.CharityByNumber)):
        rows = await registration.collect(run, route)
    elif isinstance(route, operators.OperatorRoute):
        rows = await operators.collect(run, route)
    elif isinstance(route, organizations.OrganizationRoute):
        rows = await organizations.collect(run, route)
    elif isinstance(route, entertainment.EntertainmentRoute):
        rows = await entertainment.collect(run, route)
    elif isinstance(route, holdings.HoldingsRoute):
        rows = await holdings.collect(run, route)
    elif isinstance(route, software_media.PackageRoute) and route.selection:
        rows = await software_media.collect(run, route)
    elif isinstance(route, packages.PackageClue):
        rows = await packages.collect(run, route)
    elif isinstance(route, papers.PaperRoute):
        rows = await papers.collect(run, route)
    elif isinstance(route, banks.BankQuery):
        rows = await banks.collect(run, route)
    elif isinstance(route, places.PlaceRoute):
        rows = await places.collect(run, route)
    else:
        rows = await _lookup(run, route)
    run.conclude(rows)
    return finish(report, request)
