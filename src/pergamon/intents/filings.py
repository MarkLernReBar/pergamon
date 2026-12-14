"""Resolve a named SEC issuer before selecting the most recent requested form."""

from __future__ import annotations

import re

from pergamon.intents import Route, call
from pergamon.questions import Link, Row
from pergamon.run import Run


class LatestFiling(Route):
    form: str


_FORM = r"(?:SEC )?(?:form )?(10-K|10-Q|8-K|20-F|40-F|annual (?:report|filing))"
_PREFIX = (
    r"(?:(?:show me|find|get|give me|pull(?: up)?|I need|what is|what['’]s|"
    r"where is|link to) )?(?:the )?"
)
_LATEST = r"(?:latest|newest|most recent)"


def _annual_form() -> Route:
    return Route(
        clarify="Which register and annual form do you need? For SEC reports, specify "
        "10-K, 20-F or 40-F and the issuer's ticker, registered name or CIK.",
        scope="Annual reports can refer to different registries and forms.",
    )


def interpret(text: str) -> Route | None:
    text = text.rstrip("?.")
    # The issuer alone cannot distinguish an annual report from a particular filing form.
    if re.search(_LATEST + r" annual (?:report|filing)\b", text, re.I) and not re.search(
        r"\b(?:10-K|20-F|40-F)\b", text, re.I
    ) and re.search(r"\b(?:SEC|filed|ticker|on file)\b", text, re.I):
        return _annual_form()
    match = re.fullmatch(
        _PREFIX + _LATEST + " " + _FORM + r"(?: filing)? (?:for|from|of) (.{1,120})", text, re.I
    )
    if match:
        form, issuer = match.groups()
    elif match := re.fullmatch(
        _PREFIX + r"(.{1,120}?)['’]s " + _LATEST + " " + _FORM + r"(?: filing)?", text, re.I
    ):
        issuer, form = match.groups()
    else:
        return None
    form = form.upper()
    if form in {"ANNUAL REPORT", "ANNUAL FILING"}:
        return _annual_form()
    scope = f"Most recent {form} in the SEC recent submissions block, with its primary document."
    if cik := re.fullmatch(r"CIK[: ]+([0-9]{1,10})", issuer, re.I):
        first = call("sec", "filings.search", identifier=cik[1].zfill(10), form=form, limit=1)
    else:
        first = call("sec", "companies.search", query=issuer, limit=5)
    return LatestFiling(calls=[first], form=form, scope=scope)


async def collect(run: Run, route: LatestFiling) -> list[Row]:
    first = route.calls[0]
    issuer = None
    if first.capability == "companies.search":
        companies = await run.read(first, 5)
        if not companies:
            return []
        exact = [p for p in companies if p.record.facts.get("match") in {"ticker", "name_exact"}]
        if len(exact) != 1:
            run.note(
                "Supply an exact registered name, ticker or CIK to select one issuer.",
                incomplete=True,
            )
            candidates = [p.row() for p in companies[: run.request.limit]]
            for row in candidates:
                for fact in row.fields.values():
                    fact.confidence = "candidate"
            return candidates
        issuer = exact[0]
        cik = issuer.record.identifiers["cik"]
        first = call("sec", "filings.search", identifier=cik, form=route.form, limit=1)
    filings = await run.read(first, 1)
    if not filings:
        run.note("A missing recent filing does not rule out an older filing in the archives.")
        return []
    filing = filings[0]
    if filing.record.identifiers.get("cik") != first.options["identifier"]:
        run.note("The filing belongs to a different registrant.", incomplete=True)
        return []
    row = filing.row()
    if issuer:
        row.fields["issuer"] = issuer.fact("title")
        row.fields["issuer_cik"] = issuer.fact("identifiers.cik")
        row.fields["filing_cik"] = filing.fact("identifiers.cik")
        row.links["issuer"] = Link(
            status="match",
            reason="SEC company and filing share a CIK.",
            fields=["issuer_cik", "filing_cik"],
        )
    for field in ("url", "filed_at", "form_type", "accession_number"):
        if field not in row.fields:
            row.gaps[field] = f"Missing {field} in the SEC filing record."
    return [row]
