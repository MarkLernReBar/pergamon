"""Plan from grounded inputs. Never run a discovery hit solely because it has defaults."""

from __future__ import annotations

import re
from collections.abc import Iterator

from pergamon.intents import (
    Route,
    collections,
    contractors,
    finance,
    locations,
    organizations,
    software_media,
)
from pergamon.planning import PlanRequest, TaskPlan, _check, _reference, prepare
from pergamon.registry import ProviderRegistry
from pergamon.research import canonical_doi

_PRIVATE = re.compile(
    r"\b(?:personal|private|direct|mobile|employee|owner|ceo|contact)\s+"
    r"(?:e-?mails?|phones?|addresses?|contacts?|numbers?|details?|information)\b"
    r"|\b(?:employee (?:roster|list|directory)|credit score|login|password|"
    r"social security number|my (?:account|bill|package|medical|flight|balance))\b"
    r"|\b(?:who works (?:for|at)|list (?:all )?(?:current )?employees|"
    r"verify (?:their |his |her )?employment)\b",
    re.I,
)
_ACTION = re.compile(
    r"^(?:(?:can|could|would) you |please |help me )*(?:send|write|draft|translate|e-?mail|"
    r"message|schedule|remind|post to|sign up|book (?:a|an|my|me|the)|reserve|order|cancel|"
    r"pay|apply|buy|sell|subscribe|call|download|upload|delete|submit|publish|create a logo)\b",
    re.I,
)


def interpret(question: str) -> Route | None:
    clean = " ".join(question.split())
    if _PRIVATE.search(clean) or _ACTION.match(clean):
        return Route(
            unsupported="Use a public record lookup. Private information and external "
            "actions are outside this read-only service."
        )
    if "://" in clean:
        return Route(unsupported="Use a recognized record identifier. Arbitrary URLs are not read.")
    if cohort := contractors.interpret(clean):
        return cohort
    return next(_interpretations(clean), None)


def _interpretations(clean: str) -> Iterator[Route]:
    # A request for a specific record can include vocabulary from another domain.
    # Let a concrete interpretation outrank incidental, incomplete ones.
    missing = None
    for handler in (
        organizations.interpret,
        finance.interpret,
        software_media.interpret,
        collections.interpret,
        locations.interpret,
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
    if not route.calls or route.kind == "contractors":
        return route
    ranked = registry.rank_capabilities(text, limit=3)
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
    "board_token",
    "indicator",
    "item_id",
}


def decide(registry: ProviderRegistry, request: PlanRequest) -> tuple[TaskPlan, Route | None]:
    original = prepare(registry, request)
    if request.inputs or registry.exact_capability(request.task) or _reference(request.task):
        if not original.calls:
            return original, None
        if canonical_doi(request.task):
            return original, Route(kind="papers", calls=original.calls, scope="Publication by DOI")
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
