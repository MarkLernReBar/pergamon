"""Named, repeatable paths through the registered public-data operations."""

from __future__ import annotations

import re
from collections import Counter

from pydantic import JsonValue, ValidationError

from pergamon import associations as assoc
from pergamon import erate as erate_flow
from pergamon import prospect as prospect_flow
from pergamon.errors import InvalidOptions
from pergamon.questions import Coverage, Investigation, Link, Row
from pergamon.research import (
    RecordCall,
    Research,
    ResearchRequest,
    SourceResult,
    canonical_doi,
    plan,
)
from pergamon.run import Pick, TableRun
from pergamon.tables import finish_table
from pergamon.workflow_models import (
    Company,
    CounterpartyRisk,
    Erate,
    Financials,
    GrowthSignals,
    Hiring,
    Licenses,
    Market,
    Monitor,
    Paper,
    PropertyRisk,
    Prospect,
    Spending,
    WorkflowInfo,
    WorkflowReport,
    WorkflowRequest,
    parse_workflow_request,
)


def _entry(
    name: str, title: str, scope: str, caveat: str, inputs: dict[str, JsonValue]
) -> WorkflowInfo:
    example = parse_workflow_request({"workflow": name, "inputs": inputs, "limit": 3})
    return WorkflowInfo(
        id=name,
        title=title,
        scope=scope,
        limitations=[caveat],
        input_schema=type(example.inputs).model_json_schema(),
        example=example,
    )


_DIRECTORY = [
    _entry(
        "company",
        "Check a company",
        "Use an LEI or legal name for registered entities and accounting parents. "
        "Use a CIK and source for a US issuer profile, industry and filings.",
        "An accounting parent is not necessarily a beneficial owner. Name searches return "
        "candidates. Use an LEI to select an entity.",
        {"lei": "6354003LMZZAKOPXLX69"},
    ),
    _entry(
        "market",
        "Build a local market list",
        "One page of active French legal entities by primary NAF activity and department.",
        "Requires an open local establishment. Excludes sole traders. This is a register "
        "sample, not an estimate of the size of the market.",
        {"activity": "62.01Z", "department": "75"},
    ),
    _entry(
        "hiring",
        "Track a hiring board",
        "Public jobs on one employer's board, filter by title or a phrase in the description.",
        "The board identifier selects the publisher. It does not verify the employer's legal "
        "identity. Listings are not a measure of hires.",
        {"provider": "greenhouse", "board": "stripe", "title": "engineer"},
    ),
    _entry(
        "spending",
        "Check federal contract awards",
        "A page of US federal contract awards with individual award and recipient details.",
        "USAspending applies the date and text filters. Confirm the recipient identifier "
        "before attributing spending. Award amounts are not payments.",
        {"keyword": "solar panels", "start_date": "2024-01-01", "end_date": "2024-12-31"},
    ),
    _entry(
        "financials",
        "Trace a financial measure",
        "One issuer and one XBRL measure in a specific unit and filing form.",
        "Comparative periods can repeat across filings. Keep each accession separate. "
        "The snapshot source requires a local import. Direct SEC reads require a contact.",
        {
            "source": "edgar-snapshot",
            "cik": "320193",
            "concept": "AccountsPayableCurrent",
            "unit": "USD",
            "form": "10-K",
        },
    ),
    _entry(
        "paper",
        "Check a publication",
        "Compare exact DOI metadata across indexes, then check Crossref update notices "
        "and deposited references.",
        "Indexes differ in coverage. An empty notice search cannot establish that a paper "
        "has never been corrected or retracted.",
        {"doi": "10.1038/nature12373"},
    ),
    _entry(
        "licenses",
        "Find licensed businesses",
        "Matching local business registrations or licenses from a selected city.",
        "A registration or license does not establish that a business is currently operating. "
        "Check each record's status, dates and jurisdiction.",
        {"site": "chicago", "query": "Starbuck"},
    ),
    _entry(
        "growth-signals",
        "Find licensed business signals",
        "Search Texas TDLR active licensees and Texas Comptroller franchise tax accounts by name.",
        "A matching name does not establish identity, current operations or a reason to contact. "
        "TDLR and Comptroller rows are separate candidates that share no identifier. Confirm "
        "license status, jurisdiction and taxpayer number before using a signal.",
        {"license_type": "AIRREF", "name": "Daikin"},
    ),
    _entry(
        "counterparty-risk",
        "Screen a counterparty",
        "Read one FMCSA carrier snapshot and search the U.S. Consolidated Screening List by name.",
        "A carrier snapshot is a point-in-time record. A screening name hit is a lead for review, "
        "not a determination of identity, sanctions status or legal risk. Screening rows answer "
        "the queried name and are not attributed to the carrier without a corresponding name.",
        {"carrier_usdot": "264184", "name": "Schneider National Carriers"},
    ),
    _entry(
        "property-risk",
        "Assess a property point",
        "Look up FEMA flood zones at a WGS84 coordinate and NOAA storm events reported for one "
        "state in a year.",
        "Flood-zone and storm records are historical or advisory. Storm rows are statewide "
        "reports, not a search around the point. They do not establish current insurance "
        "pricing, structural condition or a legal flood determination.",
        {"latitude": 25.7617, "longitude": -80.1918, "year": 2025, "state": "Florida"},
    ),
    _entry(
        "monitor",
        "Compare a saved watchlist",
        "Repeat up to 20 registered lookups and compare the returned records by source.",
        "Each run is on demand. Missing records from a bounded window are unobserved. "
        "Keep the last good baseline when a source fails.",
        {
            "calls": [
                {
                    "provider": "crossref",
                    "capability": "works.get",
                    "options": {"doi": "10.1038/nature12373"},
                },
                {
                    "provider": "gleif",
                    "capability": "lei-records.get",
                    "options": {"lei": "6354003LMZZAKOPXLX69"},
                },
            ]
        },
    ),
    _entry(
        "erate",
        "Track E-rate requests",
        "One page of certified FCC Form 470 internet-access requests for a state and funding "
        "year with bid attachments, prior funded requests, pre-discount costs and providers.",
        "Check the solicitation and amendments for deadlines. The allowable contract date "
        "concerns signing. Prior-year costs cannot establish a payment or future bid value.",
        {
            "state": "TX",
            "funding_year": 2027,
            "start_date": "2026-12-08",
            "end_date": "2026-12-14",
        },
    ),
    _entry(
        "prospect",
        "Find and enrich business prospects",
        "Search US directory listings for one company or a local market, or find dated "
        "Chicago license issues and moves with city-listed principals.",
        "Directory contacts, roles and size ranges are published claims. Check conflicting "
        "fields and confirm the business before use. A license event cannot establish "
        "a new company, a purchase, or consent to outreach.",
        {"query": "Magnetic Ticket", "location": "Dallas, TX", "mode": "company"},
    ),
]


def list_workflows() -> list[WorkflowInfo]:
    return [info.model_copy(deep=True) for info in _DIRECTORY]


def _call(provider: str, capability: str, **options: JsonValue) -> RecordCall:
    return RecordCall(
        provider=provider,
        capability=capability,
        options={key: value for key, value in options.items() if value is not None},
    )


def _parents(lei: str) -> RecordCall:
    return _call("gleif", "lei-records.parents", lei=lei.upper())


def _issuer(source: str, cik: str) -> RecordCall:
    if source == "sec":
        return _call(source, "companies.get", identifier=cik)
    return _call(source, "issuers.search", cik=cik, limit=1)


def plan_workflow(request: WorkflowRequest) -> tuple[list[RecordCall], list[str]]:
    limit = request.limit
    if isinstance(request, Company):
        if request.inputs.cik and request.inputs.source:
            source, cik = request.inputs.source, request.inputs.cik
            filings = (
                _call(source, "filings.search", identifier=cik, limit=limit)
                if source == "sec"
                else _call(source, "filings.history", cik=cik, limit=limit)
            )
            return [_issuer(source, cik), filings], []
        if request.inputs.lei:
            return [_parents(request.inputs.lei)], []
        return [
            _call(
                "gleif",
                "lei-records.search",
                query=request.inputs.legal_name,
                field="entity.legalName",
                limit=limit,
            )
        ], [
            "Follow one exact legal name and jurisdiction only when the search is exhaustive "
            "and the match has an LEI. Otherwise return candidates for selection."
        ]
    if isinstance(request, Market):
        return [
            _call(
                "fr-recherche-entreprises",
                "companies.market",
                **request.inputs.model_dump(),
                limit=limit,
            )
        ], []
    if isinstance(request, Hiring):
        board = request.inputs.board
        provider = request.inputs.provider
        description = request.inputs.description
        if provider == "greenhouse":
            # Full text is optional upstream; fetch it only when a phrase must match it.
            call = _call(
                provider, "jobs.list", board_token=board, include_content=bool(description)
            )
        elif provider == "ashby":
            call = _call(provider, "board.get", board_name=board)
        elif provider == "workable":
            call = _call(provider, "jobs.list", account=board)
        else:
            call = _call(provider, "postings.list", site=board, limit=limit)
        return [
            call.model_copy(
                update={"match_title": request.inputs.title, "match_description": description}
            )
        ], []
    if isinstance(request, Spending):
        filters = request.inputs
        return [
            _call(
                "usaspending",
                "awards.search",
                query=filters.keyword,
                recipient_search_text=[filters.recipient] if filters.recipient else None,
                start_date=filters.start_date.isoformat(),
                end_date=filters.end_date.isoformat(),
                page=filters.page,
                limit=limit,
            )
        ], [f"Read up to {limit} award details by generated award ID. Preserve unmatched results."]
    if isinstance(request, Financials):
        f = request.inputs
        return [
            _issuer(f.source, f.cik),
            _call(f.source, "financials.concept", **f.model_dump(exclude={"source"}), limit=limit),
        ], []
    if isinstance(request, Paper):
        calls = plan(
            ResearchRequest(
                topic="papers",
                query=request.inputs.doi,
                providers=["crossref", "europepmc"],
                limit=limit,
            )
        ).calls
        return [
            *calls,
            _call("crossref", "works.updates", doi=request.inputs.doi, limit=limit),
            _call("crossref", "works.references", doi=request.inputs.doi, limit=limit),
        ], [
            "If the indexes cannot corroborate this DOI, try OpenAlex by exact DOI. "
            "If Crossref has no match, also try DataCite until two indexes agree."
        ]
    if isinstance(request, Licenses):
        return [
            _call(
                "business-licenses", "businesses.search", **request.inputs.model_dump(), limit=limit
            )
        ], []
    if isinstance(request, GrowthSignals):
        growth = request.inputs
        return [
            _call(
                "texas-tdlr-licenses",
                "licenses.search",
                license_type=growth.license_type,
                name=growth.name,
                limit=limit,
            ),
            _call(
                "texas-comptroller-franchise-tax",
                "account_status.search",
                name=growth.name,
                limit=limit,
            ),
        ], [
            "Treat every row as a candidate. Confirm the legal entity and current status at the "
            "publisher before acting on a license or registration."
        ]
    if isinstance(request, CounterpartyRisk):
        counterparty = request.inputs
        return [
            _call(
                "fmcsa-safer",
                "carriers.get",
                query=counterparty.carrier_usdot,
                kind="USDOT",
            ),
            _call(
                "consolidated-screening-list",
                "entities.search",
                query=counterparty.name,
                limit=limit,
            ),
        ], [
            "A name-only screening match is not an identity match. Review aliases, dates of birth, "
            "citizenships and source list before escalating."
        ]
    if isinstance(request, PropertyRisk):
        property_risk = request.inputs
        return [
            _call(
                "fema-nfhl",
                "flood_zones.lookup",
                latitude=property_risk.latitude,
                longitude=property_risk.longitude,
            ),
            _call(
                "noaa-storm-events",
                "events.search",
                year=property_risk.year,
                state=property_risk.state,
                event_type=property_risk.event_type,
                limit=limit,
            ),
        ], [
            "Flood-zone and storm records are context, not a property inspection or an insurance "
            "quote. Check the effective FIRM panel and event date before relying on them."
        ]
    if isinstance(request, Erate):
        return [
            erate_flow.applications_call(request.inputs, limit),
            erate_flow.applications_count_call(request.inputs),
        ], [
            "Then read prior funding in batches of 20 for this page's billed "
            "entity numbers, filtered to Current, Funded, prior-year data transmission or "
            "internet access. List bid attachments by application without opening the files."
        ]
    if isinstance(request, Prospect):
        return prospect_flow.plan(request)
    return request.inputs.calls, []


_Work = TableRun[WorkflowReport]


def _link(row: Row, other: Pick, relation: str, key: str, reason: str) -> None:
    """Retain both records and their citations when a verified key joins them."""
    prefix = relation + "."
    fields = other.row().fields
    row.fields.update({prefix + name: cell for name, cell in fields.items()})
    row.links[relation] = Link(status="match", reason=reason, fields=[key, prefix + "identifiers"])


def _complete_page(source: SourceResult) -> bool:
    return bool(
        source.status in ("ok", "empty")
        and source.page
        and source.page.total is not None
        and source.page.total == source.page_records
        and not source.page.next_cursor
        and not source.next_call
        and not source.incomplete
    )


def _parent_rows(run: _Work, records: list[Pick], lei: str) -> list[Row]:
    parties = {
        p.record.identifiers.get("lei"): p
        for p in records
        if p.record.facts.get("role") in ("child", "parent")
    }
    child = parties.get(lei)
    if child is None or child.record.facts.get("role") != "child":
        if records:
            run.note("The publisher returned a different entity.", incomplete=True)
        return []
    rows = [child.row()]
    roles = set()
    for p in records:
        facts = p.record.facts
        role = facts.get("role")
        if role not in ("direct", "ultimate") or facts.get("child_lei") != lei:
            continue
        roles.add(str(role))
        row = p.row()
        _link(row, child, "child", "child_lei", "The relationship names the requested LEI.")
        parent_lei = facts.get("parent_lei")
        parent = parties.get(parent_lei) if isinstance(parent_lei, str) else None
        if facts.get("status") == "parent_reported":
            if parent and parent.record.facts.get("record_found") is True:
                _link(
                    row,
                    parent,
                    "parent",
                    "parent_lei",
                    "The LEI in the relationship matches the parent register entry.",
                )
            else:
                row.gaps["parent"] = "The reported parent LEI has no readable register entry."
        elif facts.get("status") not in ("reporting_exception",):
            row.gaps["parent"] = "No unambiguous parent or reporting exception was available."
        rows.append(row)
    if roles != {"direct", "ultimate"}:
        run.note("One or more parent roles are missing.", incomplete=True)
    return rows


def _issuer_rows(run: _Work, cik: str, profile: list[Pick], filings: list[Pick]) -> list[Row]:
    target = cik.zfill(10)
    issuer = next((p for p in profile if p.record.identifiers.get("cik") == target), None)
    rows = [issuer.row()] if issuer else []
    if profile and not issuer:
        run.note("The profile did not match the requested CIK.", incomplete=True)
    for filing in filings:
        ids = filing.record.identifiers
        if ids.get("cik") != target or not ids.get("accession_number"):
            run.note("Excluded a filing without a matching CIK and accession.", incomplete=True)
            continue
        row = filing.row()
        if issuer:
            _link(row, issuer, "issuer", "identifiers", "The filing and profile share a CIK.")
        else:
            row.gaps["issuer"] = "Issuer profile unavailable."
        rows.append(row)
    if issuer and len(rows) == 1:
        rows[0].gaps["filings"] = "No filings confirmed in this source's reporting window."
    return rows


async def _company(run: _Work, request: Company, records: list[Pick]) -> list[Row]:
    inputs = request.inputs
    if inputs.lei:
        return _parent_rows(run, records, inputs.lei.upper())
    if not records:
        return []
    jurisdiction = inputs.jurisdiction
    name = (inputs.legal_name or "").casefold()
    exact = [
        p
        for p in records
        if p.record.title.casefold() == name
        and (not jurisdiction or p.record.facts.get("jurisdiction") == jurisdiction)
    ]
    if len(exact) == 1 and _complete_page(run.report.sources[0]):
        lei = exact[0].record.identifiers.get("lei")
        if lei:
            [related] = await run.read_many([_parents(lei)], 5)
            matched = _parent_rows(run, related, lei)
            if matched:
                _link(
                    matched[0],
                    exact[0],
                    "search",
                    "identifiers",
                    "The selected search result and child record share an LEI.",
                )
                return matched
    run.note("Select a candidate by LEI to verify its parent relationships.", incomplete=True)
    candidates = []
    for pick in records:
        row = pick.row()
        row.gaps["selection"] = "Candidate only. No parent relationship was attributed."
        for cell in row.fields.values():
            cell.confidence = "candidate"
        candidates.append(row)
    return candidates


async def _spending(run: _Work, awards: list[Pick]) -> list[Row]:
    if not awards:
        return []
    rows = []
    targets: list[tuple[Row, str]] = []
    for award in awards:
        row = award.row()
        generated = award.record.identifiers.get("generated_internal_id")
        if generated:
            row.key = "usaspending:" + generated
            targets.append((row, generated))
        else:
            row.gaps["award"] = "No unique generated award ID was available."
        rows.append(row)
    checked = 0
    verified = 0
    if targets:
        calls = [_call("usaspending", "awards.get", award_id=key) for _, key in targets]
        details = await run.read_many(calls, 1)
        for (row, generated), result in zip(targets, details, strict=True):
            if result:
                checked += 1
            if (
                len(result) != 1
                or result[0].record.identifiers.get("generated_internal_id") != generated
            ):
                row.gaps["award"] = "Could not confirm this generated ID in the award detail."
                continue
            verified += 1
            detail = result[0]
            _link(row, detail, "award", "identifiers", "Both records carry the generated award ID.")
            if not detail.record.identifiers.get("recipient_uei"):
                row.gaps["recipient"] = "No recipient UEI was reported on the award."
            for key in ("recipient_name", "amount", "currency"):
                left, right = row.fields.get(key), row.fields.get("award." + key)
                if left and right and left.value != right.value:
                    row.conflicts[key] = [left, right]
    run.report.coverage.investigations["award_details"] = Investigation(
        universe="Returned contract awards",
        considered=len(rows),
        checked=checked,
        verified=verified,
    )
    return rows


def _growth_rows(run: _Work, request: GrowthSignals, groups: list[list[Pick]]) -> list[Row]:
    """License and franchise-tax candidates stay separate unless names correspond."""
    license_picks, account_picks = groups[0], groups[1]
    license_rows = [pick.row() for pick in license_picks]
    license_names = [assoc.name_variants(pick.record.title) for pick in license_picks]
    account_rows = [pick.row() for pick in account_picks]
    account_names = [assoc.name_variants(pick.record.title) for pick in account_picks]
    # The order of the rows must not choose between two records of one name. Several people can
    # hold a license for one employer, so each such license still points to its only account.
    pairs = [
        (index, other)
        for index, names in enumerate(license_names)
        for other, other_names in enumerate(account_names)
        if any(assoc.same_organization_name(a, b) for a in names for b in other_names)
    ]
    per_license = Counter(index for index, _ in pairs)
    per_account = Counter(other for _, other in pairs)
    for index, other in pairs:
        if per_license[index] > 1:
            continue
        row, other_row = license_rows[index], account_rows[other]
        other_title = str(other_row.fields["title"].value)
        lic_title = str(row.fields["title"].value)
        assoc.link_record(
            row,
            account_picks[other],
            "comptroller",
            status="unresolved",
            reason=(
                f"The franchise-tax account '{other_title}' carries a corresponding name, "
                "but the two publishers share no identifier, so the records are not "
                "confirmed to be one entity."
            ),
        )
        if per_account[other] > 1:
            continue
        assoc.link_record(
            other_row,
            license_picks[index],
            "tdlr",
            status="unresolved",
            reason=(
                f"The TDLR licensee '{lic_title}' carries a corresponding name, but the "
                "two publishers share no identifier, so the records are not confirmed to "
                "be one entity."
            ),
        )
    rows: list[Row] = []
    query = request.inputs.name
    for index, row in enumerate(license_rows):
        if per_license[index] > 1:
            row.gaps["identity"] = (
                f"{per_license[index]} franchise-tax accounts carry this name. The publishers "
                "share no identifier, so none of them was attached."
            )
        elif "comptroller" not in row.links:
            row.gaps["identity"] = (
                f"Name-only candidate for '{query}'. No Comptroller account shares an "
                "identifier with this license, so no cross-source identity was attributed."
            )
        rows.append(row)
    for index, row in enumerate(account_rows):
        if per_account[index] > 1:
            row.gaps["identity"] = (
                f"{per_account[index]} TDLR licenses carry this name. The publishers share no "
                "identifier, so none of them was attached to this account."
            )
        elif per_account[index] and "tdlr" not in row.links:
            row.gaps["identity"] = (
                "A TDLR license carries this name, and so does another franchise-tax account. The "
                "publishers share no identifier, so the license was attached to neither."
            )
        elif "tdlr" not in row.links:
            row.gaps["identity"] = (
                f"Name-only candidate for '{query}'. No TDLR license shares an identifier "
                "with this account, so no cross-source identity was attributed."
            )
        rows.append(row)

    def distinct(names: list[tuple[str, ...]]) -> int:
        return len({assoc.canonical_tokens(name[0]) for name in names if name})

    if distinct(license_names) > 1 or distinct(account_names) > 1:
        run.note(
            "A name search returned several distinct names; each row is a separate candidate "
            "until an identifier confirms otherwise."
        )
    return rows


def _counterparty_rows(
    run: _Work, request: CounterpartyRisk, groups: list[list[Pick]]
) -> list[Row]:
    """Keep screening hits tied to their queried name, not to an unrelated carrier."""
    carrier_picks, hits = groups[0], groups[1]
    if not carrier_picks:
        rows = []
        for pick in hits:
            row = pick.row()
            row.gaps["carrier"] = (
                "The FMCSA snapshot was unavailable, so no screening row can be tied to a "
                "carrier subject."
            )
            rows.append(row)
        return rows
    carrier = carrier_picks[0]
    carrier_names = list(assoc.name_variants(carrier.record.title))
    dba = carrier.record.facts.get("dba_name")
    if isinstance(dba, str) and dba.strip():
        carrier_names.append(dba.strip())
    query = request.inputs.name
    rows = [carrier.row()]
    query_is_carrier = any(assoc.same_organization_name(query, name) for name in carrier_names)
    if query_is_carrier and not hits:
        rows[0].gaps["screening"] = (
            "The screening search returned no matching records. This cannot establish clearance."
            if run.report.sources[1].status == "empty"
            else "No usable screening result was available for this carrier."
        )
    if not query_is_carrier:
        rows[0].gaps["screening"] = (
            f"The screening query '{query}' does not correspond to this carrier's legal "
            "name, so screening rows below answer the queried name, not this carrier."
        )
        run.note(
            f"The screening query '{query}' does not correspond to the carrier's legal name; "
            "screening rows are leads for the queried name only."
        )
    for pick in hits:
        row = pick.row()
        hit_names = list(assoc.name_variants(pick.record.title))
        aliases = pick.record.facts.get("alt_names")
        if isinstance(aliases, str):
            hit_names.extend(assoc.screening_aliases(aliases))
        if any(
            assoc.same_organization_name(name, hit) for hit in hit_names for name in carrier_names
        ):
            assoc.link_record(
                row,
                carrier,
                "carrier",
                status="unresolved",
                reason=(
                    "The screening name corresponds to the FMCSA legal name, but the sources "
                    "publish no shared identifier, so identity is unresolved."
                ),
            )
        elif query_is_carrier:
            assoc.link_record(
                row,
                carrier,
                "carrier",
                status="different",
                reason=(
                    "The screening name and the carrier's legal name do not correspond; "
                    "review this hit as a different party."
                ),
            )
        else:
            usdot = carrier.record.identifiers.get("usdot_number", "")
            row.gaps["carrier"] = (
                f"Screening hit for the queried name '{query}'. It shares no identifier with "
                f"USDOT {usdot} ({carrier.record.title}) and the names do not correspond, so "
                "it is not attributed to the carrier."
            )
        rows.append(row)
    return rows


def _property_rows(run: _Work, request: PropertyRisk, groups: list[list[Pick]]) -> list[Row]:
    """Anchor storm rows to the point's panel state and keep statewide honesty."""
    zones, storms = groups[0], groups[1]
    point = request.inputs
    point_state: str | None = None
    point_pick: Pick | None = None
    for pick in zones:
        code = assoc.state_from_dfirm(pick.record.identifiers.get("dfirm_id", ""))
        if code:
            point_state, point_pick = code, pick
            break
    requested = assoc.state_code_for_name(point.state)
    if not zones:
        run.note(
            "The NFHL returned no flood-zone record at this point, so the point's state "
            "was not confirmed from a panel identifier."
        )
    elif requested and point_state and requested != point_state:
        run.note(
            f"The requested state ({assoc.state_name(requested)}) does not match the flood "
            f"panel's state ({assoc.state_name(point_state)}) at this point; storm rows for "
            f"{assoc.state_name(requested)} were excluded.",
            incomplete=True,
        )
    rows: list[Row] = [pick.row() for pick in zones]
    excluded = 0
    verified = 0
    for pick in storms:
        facts = pick.record.facts
        row_state = assoc.state_code_for_name(str(facts.get("STATE") or ""))
        if point_state and row_state and row_state != point_state:
            excluded += 1
            continue
        row = pick.row()
        if point_pick is not None:
            if point_state and row_state == point_state:
                assoc.link_record(
                    row,
                    point_pick,
                    "point",
                    status="match",
                    reason=(
                        f"The storm row's state ({assoc.state_name(row_state)}) matches the "
                        "state FIPS prefix of flood panel "
                        f"{point_pick.record.identifiers.get('dfirm_id', '')} at the point."
                    ),
                )
                verified += 1
            else:
                missing = (
                    "the flood panel at the point"
                    if point_state is None
                    else "the storm row's state"
                )
                assoc.link_record(
                    row,
                    point_pick,
                    "point",
                    status="unresolved",
                    reason=(
                        f"The state fit is unresolved: {missing} carries no comparable "
                        "state identifier."
                    ),
                )
        where = (
            "Statewide "
            f"{assoc.state_name(row_state) or point.state} storm report, not a search "
            "around the point"
        )
        span = assoc.distance_km(
            point.latitude, point.longitude, facts.get("BEGIN_LAT"), facts.get("BEGIN_LON")
        )
        if span is not None:
            where += f"; event center {span:,.0f} km from the point"
        row.gaps["scope"] = where + "."
        rows.append(row)
    if excluded:
        run.note(
            f"Excluded {excluded} storm rows for other states: the flood panel at the point "
            f"identifies {assoc.state_name(point_state)}.",
            incomplete=True,
        )
    run.report.coverage.investigations["storm_state_fit"] = Investigation(
        universe="Returned storm rows",
        considered=len(storms),
        checked=len(storms),
        verified=verified,
    )
    return rows


def _financials(
    run: _Work, request: Financials, issuers: list[Pick], facts: list[Pick]
) -> list[Row]:
    f = request.inputs
    cik = f.cik.zfill(10)
    issuer = next((p for p in issuers if p.record.identifiers.get("cik") == cik), None)
    output = []
    for pick in facts:
        ids = pick.record.identifiers
        data = pick.record.facts
        dimensions = data.get("dimensions")
        if (
            ids.get("cik") != cik
            or not ids.get("accession_number")
            or ids.get("concept") != f"{f.taxonomy}:{f.concept}"
            or data.get("unit") != f.unit
            or data.get("value") is None
            or not isinstance(dimensions, dict)
            or dimensions.get("form") != f.form
        ):
            run.note(
                "Excluded an observation without the requested issuer, measure, unit, "
                "form or accession.",
                incomplete=True,
            )
            continue
        row = pick.row()
        if issuer:
            _link(row, issuer, "issuer", "identifiers", "Both records name the same SEC CIK.")
        else:
            row.gaps["issuer"] = "The separate issuer lookup could not confirm this CIK."
        output.append(row)
    return output


def _fallbacks(doi: str) -> list[RecordCall]:
    return [
        RecordCall(
            provider="openalex", capability="works.get", options={"id": doi}, require_doi=doi
        ),
        RecordCall(
            provider="datacite", capability="dois.get", options={"doi": doi}, require_doi=doi
        ),
    ]


async def _paper(run: _Work, request: Paper, groups: list[list[Pick]]) -> list[Row]:
    doi = request.inputs.doi

    # Several records from one index cannot constitute independent corroboration.
    def exact(group: list[Pick]) -> bool:
        return len(group) == 1 and canonical_doi(group[0].record.identifiers.get("doi", "")) == doi

    matches = [group[0] for group in groups[:2] if exact(group)]
    for alternative in run.report.alternatives:
        if len(matches) >= 2 or (alternative.provider == "datacite" and exact(groups[0])):
            break
        [other] = await run.read_many([alternative], 1)
        if exact(other):
            matches.append(other[0])
    if not matches:
        if any(groups[:2]):
            run.note("The requested DOI did not resolve uniquely.", incomplete=True)
        return []
    first = matches[0]
    row = first.row()
    row.key = "doi:" + doi
    if len(matches) == 2:
        second = matches[1]
        provider = run.report.sources[second.source].call.provider
        _link(row, second, provider, "identifiers", "Both indexes returned the same DOI.")

        def words(title: str) -> list[str]:
            return re.findall(r"\w+", title.casefold())

        if words(first.record.title) != words(second.record.title):
            row.conflicts["title"] = [row.fields["title"], row.fields[provider + ".title"]]
    else:
        row.gaps["corroboration"] = "A unique DOI match was unavailable in a second index."
    rows = [row]
    for records, key in ((groups[2], "subject_doi"), (groups[3], "cited_by_doi")):
        for related in records:
            subject = related.record.facts.get(key)
            if not isinstance(subject, str) or canonical_doi(subject) != doi:
                run.note("Excluded a relation without a verified subject DOI.", incomplete=True)
                continue
            entry = related.row()
            _link(entry, first, "work", key, "The published relation identifies this DOI.")
            rows.append(entry)
    if "," in doi:
        row.gaps["notices"] = "Crossref cannot filter notices for a DOI containing a comma."
    return rows


def _unique(run: _Work, group: list[Pick]) -> list[Pick]:
    indexed: dict[str, Pick] = {}
    conflicts = set()
    for pick in group:
        key = pick.record.id
        if key in indexed and indexed[key].record != pick.record:
            conflicts.add(key)
        indexed[key] = pick
    if conflicts:
        run.note("Excluded conflicting records with a repeated publisher ID.", incomplete=True)
    return [item for key, item in indexed.items() if key not in conflicts]


async def run_workflow(
    service: Research, request: WorkflowRequest, request_id: str
) -> WorkflowReport:
    info = next(info for info in _DIRECTORY if info.id == request.workflow)
    calls, conditional = plan_workflow(request)
    alternatives = _fallbacks(request.inputs.doi) if isinstance(request, Paper) else []
    # Validate the entire starting plan before contacting even the first publisher.
    for call in [*calls, *alternatives]:
        try:
            service.registry.validate(call)
        except ValidationError as error:
            first = error.errors(include_url=False)[0]
            where = ".".join(map(str, first["loc"]))
            raise InvalidOptions(
                f"{call.provider} {call.capability} {where}: {first['msg']}"
            ) from error
    bypass = request.fresh or request.previous is not None
    if bypass:
        calls = [c.model_copy(update={"cache_ttl_seconds": 0}) for c in calls]
        alternatives = [c.model_copy(update={"cache_ttl_seconds": 0}) for c in alternatives]
    report = WorkflowReport(
        alternatives=alternatives,
        recipe=request.model_copy(update={"previous": None, "preview": False}),
        status="preview",
        guidance="Starting calls validated locally. No publisher was queried.",
        calls=calls,
        conditional=conditional,
        coverage=Coverage(
            scope=info.scope,
            limitations=info.limitations.copy(),
            possible_providers=sorted({c.provider for c in [*calls, *alternatives]}),
        ),
    )
    if request.preview:
        return report
    budget = len(calls) + len(alternatives)
    if isinstance(request, Spending):
        # One retry of a timed-out search, then one detail per result.
        budget += 1 + request.limit
    elif isinstance(request, Company) and request.inputs.legal_name:
        budget += 1
    elif isinstance(request, Erate):
        budget += erate_flow.FUNDING_CALLS + erate_flow.RFP_CALLS
    elif isinstance(request, Prospect):
        budget += prospect_flow.followup_budget(request)
    run = TableRun(service, report, request_id, max_calls=budget, fresh=bypass)
    window = 5 if isinstance(request, Company) and request.inputs.lei else request.limit
    columns: tuple[str, ...] = ()
    if isinstance(request, Paper):
        columns = (
            "subject_doi",
            "direction",
            "related_doi",
            "type",
            "updated",
            "label",
            "cited_by_doi",
            "is-referenced-by-count",
            "references-count",
        )
    elif isinstance(request, CounterpartyRisk):
        columns = ("dba_name", "alt_names")
    elif isinstance(request, PropertyRisk):
        columns = ("STATE", "BEGIN_LAT", "BEGIN_LON", "CZ_NAME")
    elif isinstance(request, Erate):
        columns = erate_flow.RECORD_COLUMNS
    elif isinstance(request, Prospect):
        columns = prospect_flow.columns(request)
        window = prospect_flow.search_size(request)
    results = await run.read_many(calls, window, columns=columns)
    groups = results if isinstance(request, Prospect) else [_unique(run, g) for g in results]
    if isinstance(request, Prospect):
        rows = await prospect_flow.rows(run, request, groups)
    elif isinstance(request, Company):
        if request.inputs.cik:
            rows = _issuer_rows(run, request.inputs.cik, groups[0], groups[1])
        else:
            rows = await _company(run, request, groups[0])
    elif isinstance(request, Spending):
        rows = await _spending(run, groups[0])
    elif isinstance(request, Financials):
        rows = _financials(run, request, *groups)
    elif isinstance(request, Paper):
        rows = await _paper(run, request, groups)
    elif isinstance(request, Erate):
        rows = await erate_flow.page_rows(run, request, groups)
    elif isinstance(request, Monitor):
        rows = []
        for index, group in enumerate(groups):
            for pick in group:
                row = pick.row()
                row.key = f"{index + 1}:{row.key}"
                rows.append(row)
    elif isinstance(request, GrowthSignals):
        rows = _growth_rows(run, request, groups)
    elif isinstance(request, CounterpartyRisk):
        rows = _counterparty_rows(run, request, groups)
    elif isinstance(request, PropertyRisk):
        rows = _property_rows(run, request, groups)
    else:
        rows = [pick.row() for pick in groups[0]]
        if isinstance(request, Hiring):
            source = report.sources[0]
            report.coverage.exhaustive = (
                _complete_page(source)
                and not source.unsearched
                and len(groups[0]) == len(source.records)
            )
            if source.page and source.page.total == source.page_records:
                report.coverage.total = (
                    source.matched_records
                    if request.inputs.title or request.inputs.description
                    else source.page.total
                )
    if any(source.error for source in report.sources):
        run.incomplete = True
    if isinstance(request, Prospect) and request.inputs.mode in ("new_licenses", "moves"):
        if (
            report.coverage.total is not None
            and request.inputs.page * request.limit < report.coverage.total
        ):
            run.note("More license events are available. Continue with the next numbered page.")
    elif not isinstance(request, Erate) and any(source.next_call for source in report.sources):
        run.note("More records may be available. Use the continuation in sources[].next_call.")
    run.conclude(rows)
    if isinstance(request, Company) and any("selection" in r.gaps for r in rows):
        report.guidance = "Choose an LEI from the candidates and run the company workflow with it."
    return finish_table(report, request.query_hash(), request.previous)
