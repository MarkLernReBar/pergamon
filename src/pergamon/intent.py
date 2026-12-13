"""Plan from grounded inputs. Never run a discovery hit solely because it has defaults."""

from __future__ import annotations

import re
from collections.abc import Iterator

from pergamon import operators, packages, papers, registration
from pergamon.banks import BankQuery
from pergamon.intents import (
    Route,
    call,
    civic,
    collections,
    contractors,
    entertainment,
    environment,
    exact_codes,
    filings,
    finance,
    holdings,
    jobs,
    legislation,
    locations,
    organizations,
    repositories,
    snapshots,
    software_media,
    words,
)
from pergamon.places import PlaceRoute
from pergamon.planning import PlanRequest, TaskPlan, _check, _reference, prepare
from pergamon.registry import ProviderRegistry
from pergamon.research import canonical_doi

_PRIVATE = re.compile(
    r"\b(?:personal|private|direct|mobile|employee|owner|ceo|contact)\s+"
    r"(?:e-?mails?|phones?|addresses?|contacts?|numbers?|details?|information)\b"
    r"|\b(?:employee (?:roster|list|directory)|credit score|login|password|"
    r"(?:applicant|candidate).{0,48}(?:worked at|worked for|stint|employment)|"
    r"social security number|my (?:account|bill|package|medical|flight|balance))\b"
    r"|\b(?:who works (?:for|at)|list (?:all )?(?:current )?employees|"
    r"verify (?:their |his |her )?employment|(?:still works?|is employed) (?:for|at|by)|"
    r"payroll|internal|unpublished|unposted|sealed (?:bids?|records?)|"
    r"member roster of .+ club|private (?:files?|notes?|sales)|employment status|"
    r"(?:eligib\w+ for |eligible to be )?re-?hir(?:e|ed|ing)|"
    r"credit ?(?:standing|history|assessment|worthiness)|"
    r"(?:clean |personal )?driving records?|liability (?:policy|coverage)|"
    r"(?:delivery|receiv(?:e|ed)|recipient|signed for).{0,30}"
    r"(?:registered|certified) (?:mail|letters?)|"
    r"earn(?:s|ed)? at (?:their|his|her) employer|"
    r"(?:personal|current|actual|individual) (?:salary|wages|compensation) (?:of|for)|"
    r"(?:candidates?|applicants?|employees?).{0,50}(?:interviews?|degree|diploma|salary)|"
    r"(?:interviewing|interviewed|shortlisted) (?:for|at|by)|"
    r"(?:buyer|officer|manager|committee) (?:prefers?|likes?|favou?rs?)|"
    r"meeting notes|all-hands|consultant.s survey|requisition.{0,60}(?:approved|open)|"
    r"(?:verify|confirm|check) .{1,80} (?:left|resigned|was fired)|"
    r"(?:supplier|vendor).{0,70}(?:buys|orders|purchases|sources))\b",
    re.I,
)
_PERSONAL_CHECK = re.compile(
    r"\b(?:personal|private|their|its) (?:bank|banking|customer) (?:records?|accounts?)\b"
    r"|\b(?:registered|certified) (?:mail|letters?|packages?)\b.{0,65}"
    r"\b(?:reach|deliver\w*|recei\w*|recipient)\b"
    r"|\b(?:show|list|name|identify|which|who)\b.{0,60}"
    r"\b(?:laid off|made redundant|dismissed|terminated|fired)\b",
    re.I,
)
_EDUCATION = re.compile(r"\b(?:degree|diploma|education|graduat\w*)\b", re.I)
_INDIVIDUAL = re.compile(r"\b(?:candidate|applicant|employee|individual|person)\b", re.I)
_ACTION = re.compile(
    r"^(?:(?:can|could|would) you |please |help me )*(?:send|write|draft|translate|e-?mail|"
    r"message|schedule|remind|post to|sign up|book (?:a|an|my|me|the)|reserve|order|cancel|"
    r"forward|add(?! up\b)|pay|apply|buy|sell|subscribe|call|download|upload|"
    r"delete|submit|publish|create a logo|rename|negotiate|ring|phone|contact|"
    r"(?:give|make)\b.{0,75}\b(?:a|the) (?:phone )?call|"
    r"(?:put|enter|enroll?)\b.{0,100}\b(?:on|in|into)\b.{0,50}"
    r"\b(?:list|register|registry|directory)|"
    r"register (?:my|our|this|the)\b.{0,80}\b(?:with|for|in)|"
    r"(?:sort|clean|format|deduplicate|edit|modify|move|reorder|reorgani[sz]e)\b.*"
    r"\b(?:attached|files?|folder|spreadsheet|uploads?))\b",
    re.I,
)


_UNPUBLISHED = re.compile(
    r"\b(?:(?:valuation|valued at|worth).{0,60}(?:funding|financing|round)|"
    r"(?:how much|what (?:revenue|profits?)) "
    r"did .{1,80} (?:make|earn|bring in)(?: last| this)|"
    r"(?:profits?|revenue|earnings|valuation).{0,80}"
    r"(?:private company|privately held|no accounts|no filings)|"
    r"(?:rates?|prices?|profits?|shares?) (?:will|might|could) .{0,40}"
    r"\b(?:next|future|rise|fall|tomorrow)|"
    r"(?:rates?|prices?|profits?|shares?) (?:going|headed|heading|expected to)\b.{0,40}"
    r"\b(?:next|future|tomorrow)|"
    r"(?:predict|forecast|will).{0,45}\b(?:rates?|prices?|profits?|shares?)\b.{0,40}"
    r"(?:next|future|rise|fall|tomorrow))\b",
    re.I,
)


def boundary(text: str) -> Route | None:
    """Resolve privacy, missing identity and scope before a subject can leave the process."""
    if _UNPUBLISHED.search(text):
        return Route(
            unsupported="I can check published records only. This would require "
            "unreported figures or a prediction."
        )
    if (
        _PRIVATE.search(text)
        or _PERSONAL_CHECK.search(text)
        or (_EDUCATION.search(text) and _INDIVIDUAL.search(text))
        or _ACTION.match(text)
    ):
        return Route(
            unsupported="This read-only service handles public records. It cannot "
            "confirm private relationships, retrieve private records "
            "or perform external actions."
        )
    if re.search(r"\b(?:live|real[- ]time) occupancy\b", text, re.I):
        return Route(unsupported="Public building records do not establish live occupancy.")
    if re.search(r"\b(?:queue wait|wait time|how long is the (?:wait|queue))\b", text, re.I):
        return Route(unsupported="Live service queue times are unavailable.")
    if re.search(
        r"\bconvert (?:the )?[\d,.]+ (?:contract )?(?:value|amount) (?:in)?to\b", text, re.I
    ):
        return Route(clarify="What was the amount's original currency and conversion date?")
    if re.search(r"\b[\w-]+['’]s emissions (?:in|for) [0-9]{4}\b", text, re.I):
        return Route(clarify="Which facility, reporting jurisdiction and emissions measure?")
    if re.search(r"\bmedian (?:home|house|property) sale prices?\b", text, re.I):
        return Route(clarify="Which jurisdiction and published sales series should I compare?")
    if re.search(r"\bthe (?:city|county|state) (?:pay|paid)\b", text, re.I):
        return Route(clarify="Which agency, payment period and registered vendor do you mean?")
    if re.search(
        r"\b(?:how many employees|number of employees|employee count|headcount)\b", text, re.I
    ):
        return Route(
            clarify="Which dated public filing and company identifier should I check? "
            "An organization registration does not establish current staffing."
        )
    if re.search(r"\bfilings?\b", text, re.I) and re.search(
        r"\b(?:last|past|previous)\s+(?:\w+\s+)?years?\b", text, re.I
    ) and not re.search(r"\b(?:CIK|ticker|[A-Z]{2,5})\b", text):
        return Route(
            clarify="Which filing jurisdiction and issuer identifier? For US public "
            "companies, supply the ticker or CIK."
        )
    if (
        re.search(
            r"\b(?:savings?|deposits?|mortgages?|loans?|money market|checking accounts?)\b",
            text,
            re.I,
        )
        and re.search(r"\b(?:rates?|apy|apr|yield|interest)\b", text, re.I)
        and not re.search(r"\b(?:unemployment|exchange|inflation) rates?\b", text, re.I)
    ):
        return Route(
            clarify="Which dated rate sheet and account product? FDIC balance sheets "
            "do not include retail rates."
        )
    if re.search(
        r"\b(?:registered (?:agents?|officers?|directors?)|"
        r"(?:agents?|officers?|directors?) registered)\b",
        text, re.I,
    ):
        return Route(
            clarify="Supply the filing jurisdiction and registration number. "
            "Only some registries publish agents or officers."
        )
    if re.search(r"\b(?:kroner|krona|krone|peso|rupee)s?\b", text, re.I) and not re.search(
        r"\b(?:Danish|Norwegian|Swedish|Mexican|Indian|DKK|NOK|SEK|MXN|INR)\b", text, re.I
    ):
        return Route(clarify="Which two ISO currency codes and reference date should I use?")
    if (
        re.search(r"\b(?:book|novel|work)\s+(?:titled|called|named)\b", text, re.I)
        and re.search(r"\b(?:publish(?:ed|ing)|publication|edition|year)\b", text, re.I)
        and not re.search(r"\b(?:by|ISBN|OL\d+W|\d{4})\b", text, re.I)
    ):
        return Route(
            clarify="Which edition, author, ISBN, or work ID? A title alone "
            "can refer to different works and publication dates."
        )
    if re.search(
        r"\b(?:(?:non[- ]?profit|tax.exempt|charit(?:y|able)) status|"
        r"(?:recogni[sz]ed|registered|classified|listed|qualif(?:y|ies)) as "
        r"(?:an? )?(?:non[- ]?profit|tax.exempt|charity))\b", text, re.I
    ) and not re.search(
        r"\b(?:EIN|IRS|US|UK|U\.S|[0-9]{2}-?[0-9]{7}|in [A-Z]{2}|United States|"
        r"United Kingdom|England and Wales|charity number)\b", text
    ):
        return Route(
            clarify="Which registry jurisdiction or tax identifier? A shared name "
            "does not establish tax status."
        )
    if (
        re.search(r"\bcomplaints?\b", text, re.I)
        and re.search(r"\b(?:how many|total|number of|count)\b", text, re.I)
        and not re.search(r"\b(?:CFPB|Consumer Financial Protection Bureau)\b", text, re.I)
    ):
        return Route(
            clarify="Which regulator, jurisdiction and period? Include the company name "
            "and product. A single complaints register cannot establish an overall total."
        )
    if (
        re.search(r"\b(?:how much|how many|what share|total|sum of|count of|add up)\b", text, re.I)
        and re.search(
            r"\b(?:grants?|contract value|contracts?|awards?|procurement notices?)\b", text, re.I
        )
        and not re.search(r"\b(?:UEI|[A-Z0-9]{12}|award ID)\b", text)
    ):
        return Route(
            clarify="Specify the agency, period and unique recipient or award ID. "
            "A keyword search cannot establish a complete award total."
        )
    if "://" in text:
        return Route(unsupported="Use a recognized record identifier. Arbitrary URLs are not read.")
    return None


def interpret(question: str) -> Route | None:
    clean = " ".join(question.split())
    if restricted := boundary(clean):
        return restricted
    if filing := filings.interpret(clean):
        return filing
    if snapshot := snapshots.interpret(clean):
        return snapshot
    if collections.archive_item_id(clean):
        return collections.interpret(clean)
    wiki = re.fullmatch(
        r"(?:find|look up|search for|show|get)\s+(?:(?:a|the)\s+)?wikidata\s+"
        r"(?:entit(?:y|ies)|items?|records?)\s+(?:for|about|matching)\s+(.+?)[?.]?",
        clean,
        re.I,
    )
    if wiki:
        subject = wiki[1].strip(" \"'“”")
        if subject:
            return Route(
                calls=[call("wikidata", "entities.search", query=subject, limit=10)],
                scope="Matching Wikidata catalog entries",
            )
    if coded := exact_codes.interpret(clean):
        if coded.calls or coded.unsupported or re.search(
            r"\b(?:ICAO|METAR|aviation|airport|aerodrome|bar\s?code|GitHub)\b", clean, re.I
        ):
            return coded
    if term := words.interpret(clean):
        if term.lookup != "creature" or words.explicit_creature(clean):
            return term
    if literature := repositories.interpret(clean):
        return literature
    if catalog := civic.catalog(clean):
        return catalog
    if domestic := registration.interpret(clean):
        return domestic
    if operator := operators.interpret(clean):
        return operator
    if cohort := contractors.interpret(clean):
        return cohort
    return next(_interpretations(clean), None)


def _interpretations(clean: str) -> Iterator[Route]:
    # A request for a specific record can include vocabulary from another domain.
    # Let a concrete interpretation outrank incidental, incomplete ones.
    missing = None
    for handler in (
        papers.interpret,
        packages.interpret,
        entertainment.research_route,
        jobs.interpret,
        legislation.interpret,
        civic.interpret,
        environment.interpret,
        finance.interpret,
        holdings.interpret,
        locations.interpret,
        organizations.interpret,
        software_media.interpret,
        collections.interpret,
    ):
        parsed = handler(clean)
        if parsed is not None:
            if parsed.unsupported or parsed.calls:
                yield parsed
            elif missing is None:
                missing = parsed
    if missing:
        yield missing


def _ground(registry: ProviderRegistry, text: str, route: Route) -> Route:
    """Use independent retrieval to veto a plausible but off-topic interpretation."""
    if (
        not route.calls
        or route.kind == "contractors"
        or isinstance(
            route,
            (
                BankQuery,
                filings.LatestFiling,
                civic.CatalogRoute,
                exact_codes.CodeQuery,
                words.WordQuery,
                repositories.RepositoryQuery,
                papers.PaperRoute,
                operators.OperatorRoute,
                registration.DomesticRegister,
                holdings.HoldingsRoute,
                packages.PackageClue,
                entertainment.EntertainmentRoute,
            ),
        )
    ):
        return route
    if (
        route.kind == "weather"
        and route.calls[0].provider in {"openmeteo", "zippopotam"}
        and re.search(r"\b(weather|forecasts?|rain|how hot|how cold|temperatures?)\b", text, re.I)
    ):
        return route
    if isinstance(route, PlaceRoute) and re.search(
        r"\b(?:coordinates?|latitude|longitude|postcode|postal code|zip|gazetteer|map record|"
        r"station|bike[- ]?share|bike sharing|UIC)\b",
        text,
        re.I,
    ):
        return route
    if isinstance(route, organizations.OrganizationRoute) and re.search(
        r"\b(?:LEI|SIREN|ROR|EIN|legal entity identifier|organi[sz]ation number|Brreg|NACE)\b",
        text,
        re.I,
    ):
        return route
    if route.calls[0].provider == "wikidata" and re.search(r"\bwikidata\b", text, re.I):
        return route
    if route.calls[0].provider == "internetarchive" and route.calls[0].capability == "items.get":
        return route
    ranked = registry.rank_capabilities(text, limit=3)
    if any(
        c.capability == "city.postal_codes"
        or c.capability == "places.reverse"
        and re.search(r"\b(?:city|street|district|postal|address)\b", text, re.I)
        for c in route.calls
    ):
        return route
    if not ranked or any((c.provider, c.capability) in ranked for c in route.calls):
        return route
    # A typed record ID is a stronger signal than vocabulary about its contents.
    if any(c.options.keys() & _RECORD_KEYS for c in route.calls):
        return route
    for other in _interpretations(text):
        if any((c.provider, c.capability) in ranked for c in other.calls):
            return other
    return Route(
        clarify="I found related sources, but could not verify which lookup you meant. "
        "Specify the record type, jurisdiction or identifier."
    )


_RECORD_KEYS = {
    "artwork_id",
    "doi",
    "pmid",
    "work_id",
    "ein",
    "lei",
    "cnpj",
    "siren",
    "ror_id",
    "vin",
    "organisation_number",
    "cert",
    "orgid",
    "vat_number",
    "country_code",
    "series_ids",
    "postal_code",
    "postcode",
    "board_token",
    "base",
    "indicator",
    "item_id",
}


def decide(registry: ProviderRegistry, request: PlanRequest) -> tuple[TaskPlan, Route | None]:
    original = prepare(registry, request)
    if request.inputs or registry.exact_capability(request.task) or _reference(request.task):
        if not original.calls:
            return original, None
        if doi := canonical_doi(request.task):
            return original, papers.exact(
                Route(kind="papers", calls=original.calls, scope="Publication by DOI"), doi
            )
        return original, Route(calls=original.calls)
    if original.route == "alternative":
        return original, None
    route = interpret(request.task)
    if not route:
        original.calls = []
        original.guidance = (
            "Specify a supported public lookup, including the subject and its identifier."
            if original.candidates
            else "No supported public lookup identified."
        )
        return original, None
    if (
        route.calls
        and any(
            c.provider == "frankfurter"
            and c.capability.startswith("rates.")
            and not c.options.get("symbols")
            for c in route.calls
        )
        and not re.search(r"\b(?:all|currencies|rates)\b", request.task, re.I)
    ):
        route = Route(clarify="Which two currencies and reference date should I compare?")
    route = _ground(registry, request.task, route)
    checked = [_check(registry, c) for c in route.calls]
    ready = [c for c, match in zip(route.calls, checked, strict=True) if match.status == "ready"]
    seen = {(c.provider, c.capability) for c in checked}
    others = [c for c in original.candidates if (c.provider, c.capability) not in seen]
    guidance = (
        route.clarify
        or route.unsupported
        or (
            route.scope
            if len(ready) == len(checked)
            else "Check input fields or source configuration."
        )
    )
    return TaskPlan(
        route="unmatched" if route.unsupported else "discovery",
        candidates=(checked + others)[: request.candidates],
        calls=ready if len(ready) == len(checked) else [],
        guidance=guidance,
    ), route


def plan_question(registry: ProviderRegistry, request: PlanRequest) -> TaskPlan:
    return decide(registry, request)[0]
